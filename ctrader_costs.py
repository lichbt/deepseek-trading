"""Single source of truth for cTrader swap, commission, and spread costs.

Resolution order for cTrader rollover swap and commission:
  1. Explicit per-run override (e.g. `swap_pct_override` for historical crypto).
  2. Hardcoded measured/curated tables (`SWAP_PER_UNIT_DAY`,
     `SWAP_PCT_NOTIONAL_DAY`, `CTRADER_COMMISSION`) — verified accruals and
     validated rate-card entries.
  3. Auto-captured live broker cost card (`ctrader_cost_card.json`), dumped
     once per boot by `fix_runner.dump_venue_cost_card` from the venue's own
     `ProtoOASymbolByIdReq` payload. Automatically covers newly added
     instruments (e.g. `LTC_USD`, `CN50_USD`) without manual dict edits.
  4. `0.0` only when absent from both the tables and the live card (flagged
     explicitly by `is_swap_costed` / `is_commission_costed`).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Measured / curated rollover swap tables (USD per unit/day or fraction of
# notional/day). Preserved verbatim so measured accruals stay the authority
# and existing swap-table invariants continue to hold.
# ---------------------------------------------------------------------------
SWAP_PER_UNIT_DAY: Dict[str, float] = {
    'AUD_USD':    -0.000082,   # from Friday triple / 3
    'BTC_USD':   -60.0,
    'ETH_USD':    -4.0,
    'EUR_GBP':    -0.000090,
    'EUR_USD':    -0.000097,
    'GBP_USD':    -0.000084,   # card: swapLong -0.84 @pip 4
    'LTC_USD':    -0.76,       # card 2026-12-28: swapLong/Short -7600.0 @pip 4 (provisional; ~347%/yr @$80)
    'NAS100_USD': -3.577,      # measured 2026-09-04 (card -3.575, 0.06% err)
    'USD_CHF':    -0.000140,
    'WTICO_USD':  -0.70,       # measured 2026-08-27
    'XAG_USD':    -0.042800,
    'XAU_USD':    -0.890,
    'NATGAS_USD': -0.005200,   # card: swapLong -0.052 @pip 1 (provisional)
    'XCU_USD':    -0.0004341,  # measured 2026-08-27 (-0.000440, 1.4% err)
}

# Rates produced by the published-card rule rather than confirmed by a live
# accrual. `scripts/swap_log.py --report` highlights these.
SWAP_DERIVED = {
    'NATGAS_USD', 'AU200_AUD',
    'EUR_JPY', 'GBP_JPY', 'GBP_USD', 'USD_JPY', 'NZD_USD', 'LTC_USD',
}

SWAP_PCT_NOTIONAL_DAY: Dict[str, float] = {
    'DE30_EUR':   -0.0002306,  # verified vs card 2026-09-07 (0.7% at 25,828)
    'SPX500_USD': -0.0001881,  # confirmed 2026-09-03 accrual (0.4% err)
    'AU200_AUD':  -0.0003112,  # card: swapLong -26.0 @pip 1 / 8353.5
    'HK33_HKD':   -0.0000251,  # confirmed 2026-12-29 accrual (pos 5742792, 5.64u short, 5d -$0.85 vs card -$0.859, 1.0% err)
    'UK100_GBP':  -0.00019648, # card: swapLong -1.8 @pip 0 / 9161.2
    'NZD_USD':    -0.0000472,  # card: swapLong -0.27 @pip 4 / 0.572
    'EUR_JPY':    -0.0001011,  # card: swapLong -1.728 @pip 2 / 170.871
    'GBP_JPY':    -0.0001586,  # card: swapLong -3.17 @pip 2 / 199.831
    'USD_JPY':    -0.0000905,  # card: swapLong -1.38 @pip 2 / 152.566
    'WHEAT_USD':  -0.000120,   # placeholder, no source — unroutable, inert
}

# Accrue every calendar day and take NO Friday multiple (swapRollover3Days=0).
SWAP_SEVEN_DAY_NO_TRIPLE = {'BTC_USD', 'ETH_USD', 'LTC_USD'}
# Accrue seven days AND take the Friday triple on top (~5 days per weekend).
SWAP_SEVEN_DAY_PLUS_TRIPLE = {'WTICO_USD'}

# Counterfactual .t swap-free listings (orders rejected on live venue).
TEE_SWAP_FREE = {
    'BCO_USD', 'DE30_EUR', 'EUR_USD', 'NAS100_USD',
    'WTICO_USD', 'XAG_USD', 'XAU_USD',
}

# USD per SIDE on cTrader:
#   'per_base_unit' -> USD per 1 base unit (commissionType 2, USD_PER_LOT)
#   'pct_notional'  -> fraction of USD notional (commissionType 3 / 1)
CTRADER_COMMISSION: Dict[str, Tuple[str, float]] = {
    'AUD_USD': ('per_base_unit', 2e-5), 'EUR_GBP': ('per_base_unit', 2e-5),
    'EUR_JPY': ('per_base_unit', 2e-5), 'EUR_USD': ('per_base_unit', 2e-5),
    'GBP_JPY': ('per_base_unit', 2e-5), 'GBP_USD': ('per_base_unit', 2e-5),
    'USD_CHF': ('per_base_unit', 2e-5), 'USD_JPY': ('per_base_unit', 2e-5),
    'NZD_USD': ('per_base_unit', 2e-5),
    'XAU_USD': ('pct_notional', 1e-5), 'XAG_USD': ('pct_notional', 1e-5),
    'XCU_USD': ('pct_notional', 1e-5), 'XPT_USD': ('pct_notional', 1e-5),
    'XPD_USD': ('pct_notional', 1e-5),
    'BTC_USD': ('pct_notional', 3e-4), 'ETH_USD': ('pct_notional', 3e-4),
    'LTC_USD': ('pct_notional', 3e-4),
    'WTICO_USD': ('pct_notional', 3e-4), 'NATGAS_USD': ('pct_notional', 3e-4),
    'NAS100_USD': ('pct_notional', 0.0), 'DE30_EUR': ('pct_notional', 0.0),
    'SPX500_USD': ('pct_notional', 0.0), 'AU200_AUD': ('pct_notional', 0.0),
    'HK33_HKD': ('pct_notional', 0.0),
}

# ---------------------------------------------------------------------------
# Live broker cost card (`ctrader_cost_card.json`) parsing & caching
# ---------------------------------------------------------------------------
_CARD_CACHE: Dict[str, Any] = {'path': None, 'mtime': None, 'data': {}}


def clear_cost_card_cache() -> None:
    """Reset the in-process broker cost card cache (for tests/reloads)."""
    _CARD_CACHE['path'] = None
    _CARD_CACHE['mtime'] = None
    _CARD_CACHE['data'] = {}


def default_cost_card_write_path() -> Path:
    """Where `fix_runner.dump_venue_cost_card` writes on boot."""
    env = os.getenv('CTRADER_COST_CARD_PATH')
    if env:
        return Path(env)
    data_dir = Path('/data')
    if data_dir.is_dir() and os.access(data_dir, os.W_OK):
        return data_dir / 'ctrader_cost_card.json'
    return REPO_ROOT / 'reports' / 'ctrader_cost_card.json'


def _candidate_card_paths(explicit: Optional[str | Path] = None) -> list[Path]:
    if explicit:
        return [Path(explicit)]
    paths: list[Path] = []
    env = os.getenv('CTRADER_COST_CARD_PATH')
    if env:
        paths.append(Path(env))
    paths.extend([
        Path('/data/ctrader_cost_card.json'),
        REPO_ROOT / 'reports' / 'ctrader_cost_card.json',
        REPO_ROOT / 'ctrader_cost_card.json',
    ])
    return paths


def load_broker_cost_card(path: Optional[str | Path] = None) -> Dict[str, dict]:
    """Return `{instrument: entry}` from the auto-captured broker cost card,
    or `{}` when no card file exists. Cached by `(path, mtime)`."""
    chosen: Optional[Path] = None
    for p in _candidate_card_paths(path):
        if p.is_file():
            chosen = p
            break
    if chosen is None:
        return {}
    try:
        mtime = chosen.stat().st_mtime
    except OSError:
        return {}
    if _CARD_CACHE['path'] == str(chosen) and _CARD_CACHE['mtime'] == mtime:
        return _CARD_CACHE['data']
    try:
        raw = json.loads(chosen.read_text())
        insts = raw.get('instruments', raw) if isinstance(raw, dict) else {}
        if not isinstance(insts, dict):
            insts = {}
    except Exception:
        return {}
    _CARD_CACHE['path'] = str(chosen)
    _CARD_CACHE['mtime'] = mtime
    _CARD_CACHE['data'] = insts
    return insts


def decode_commission(raw: Any, commission_type: Any,
                      lot_size: Any = None) -> Optional[Tuple[str, float]]:
    """Decode cTrader ProtoOASymbol `commission` + `commissionType` into
    `(kind, rate)` matching `CTRADER_COMMISSION`.

    cTrader `commission` is scaled by 100 (`raw / 100` is USD):
      type 1 (USD_PER_MILLION) -> raw/100 USD per $1,000,000 notional
      type 2 (USD_PER_LOT)     -> raw/100 USD per lot (lot = lot_size/100 base units)
      type 3 (PCT_OF_VALUE)    -> raw/100 USD per $100,000 notional
    """
    if raw is None:
        return None
    val = float(raw)
    if val == 0.0:
        return ('pct_notional', 0.0)
    ctype = int(commission_type) if commission_type is not None else None
    usd = val / 100.0
    if ctype == 2:
        if not lot_size or float(lot_size) <= 0:
            return None
        base_units_per_lot = float(lot_size) / 100.0
        return ('per_base_unit', usd / base_units_per_lot)
    if ctype == 3:
        return ('pct_notional', usd / 100_000.0)
    if ctype == 1:
        return ('pct_notional', usd / 1_000_000.0)
    return None


TRADING_MODES: Dict[int, str] = {
    0: 'ENABLED',
    1: 'DISABLED_WITHOUT_PENDINGS_EXECUTION',
    2: 'DISABLED_WITH_PENDINGS_EXECUTION',
    3: 'CLOSE_ONLY_MODE',
}


def parse_symbol_cost_payload(sym: Any, spec: Optional[dict] = None) -> dict:
    """Extract normalized swap, commission, and tradability/schedule fields from
    a `ProtoOASymbol`."""
    spec = spec or {}
    pip = getattr(sym, 'pipPosition', None)
    if pip is None:
        pip = spec.get('pip_position')
    lot_size = getattr(sym, 'lotSize', None) or spec.get('lot_size')
    sl = getattr(sym, 'swapLong', None)
    ss = getattr(sym, 'swapShort', None)
    calc_type = getattr(sym, 'swapCalculationType', None)
    roll3 = getattr(sym, 'swapRollover3Days', None)
    comm_raw = getattr(sym, 'commission', None)
    comm_type = getattr(sym, 'commissionType', None)
    tm = getattr(sym, 'tradingMode', None)
    ess = getattr(sym, 'enableShortSelling', None)
    sched_tz = getattr(sym, 'scheduleTimeZone', None) or None
    raw_sched = getattr(sym, 'schedule', None)
    schedule = ([[int(iv.startSecond), int(iv.endSecond)] for iv in raw_sched]
                if raw_sched else None)
    raw_holidays = getattr(sym, 'holiday', None)
    holidays = None
    if raw_holidays:
        holidays = [
            {
                'name': getattr(h, 'name', '') or '',
                'date_days': int(getattr(h, 'holidayDate', 0)),
                'recurring': bool(getattr(h, 'isRecurring', False)),
                'start_second': int(getattr(h, 'startSecond', 0)),
                'end_second': int(getattr(h, 'endSecond', 0)),
                'timezone': getattr(h, 'scheduleTimeZone', None) or None,
            }
            for h in raw_holidays
        ]

    swap_per_unit_day_quote: Optional[float] = None
    swap_pct_notional_day: Optional[float] = None
    # cTrader swapCalculationType: 0 = PIPS, 1 = PERCENTAGE (annual % of notional)
    if sl is not None:
        sl_f = float(sl)
        if calc_type == 1:
            swap_pct_notional_day = (sl_f / 100.0) / 365.0
        elif pip is not None:
            swap_per_unit_day_quote = sl_f / (10.0 ** int(pip))

    comm = decode_commission(comm_raw, comm_type, lot_size=lot_size)
    return {
        'symbol_id': int(getattr(sym, 'symbolId', spec.get('symbol_id', 0))),
        'pip_position': int(pip) if pip is not None else None,
        'lot_size': int(lot_size) if lot_size is not None else None,
        'swap_long': float(sl) if sl is not None else None,
        'swap_short': float(ss) if ss is not None else None,
        'swap_calculation_type': int(calc_type) if calc_type is not None else None,
        'swap_rollover_3days': int(roll3) if roll3 is not None else None,
        'swap_per_unit_day_quote': swap_per_unit_day_quote,
        'swap_pct_notional_day': swap_pct_notional_day,
        'commission_raw': float(comm_raw) if comm_raw is not None else None,
        'commission_type': int(comm_type) if comm_type is not None else None,
        'commission': list(comm) if comm is not None else None,
        'trading_mode': int(tm) if tm is not None else None,
        'trading_mode_name': TRADING_MODES.get(int(tm), str(tm)) if tm is not None else None,
        'enable_short_selling': bool(ess) if ess is not None else None,
        'schedule_timezone': str(sched_tz) if sched_tz else None,
        'schedule': schedule,
        'holidays': holidays,
    }


def build_cost_card_document(instruments: Dict[str, dict],
                             account_id: Any = None) -> dict:
    """Wrap parsed per-instrument cost dicts in a versioned JSON envelope."""
    return {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'account_id': account_id,
        'instruments': instruments,
    }


def _card_entry(instrument: str,
                cost_card: Optional[Dict[str, dict]] = None) -> Optional[dict]:
    card = cost_card if cost_card is not None else load_broker_cost_card()
    entry = card.get(instrument)
    return entry if isinstance(entry, dict) else None


def is_swap_costed(instrument: str,
                   cost_card: Optional[Dict[str, dict]] = None) -> bool:
    """True when `instrument` has a swap rate in hardcoded tables OR broker card."""
    if instrument in SWAP_PER_UNIT_DAY or instrument in SWAP_PCT_NOTIONAL_DAY:
        return True
    entry = _card_entry(instrument, cost_card)
    if not entry:
        return False
    return (entry.get('swap_per_unit_day_quote') is not None
            or entry.get('swap_pct_notional_day') is not None)


def is_commission_costed(instrument: str,
                         cost_card: Optional[Dict[str, dict]] = None) -> bool:
    """True when `instrument` has a commission spec in hardcoded table OR broker card."""
    if instrument in CTRADER_COMMISSION:
        return True
    entry = _card_entry(instrument, cost_card)
    return bool(entry and entry.get('commission') is not None)


def half_spread(instrument, units, price, quote_to_usd):
    """Cost in USD of ONE side of a round trip, using the repo's spread model.

    Prefers the measured cTrader spread card (`get_spread_pct`) and falls back
    to the OANDA pip model only for instruments absent from that card.
    """
    from pipeline_utils import get_pip_value, get_spread_pips, get_spread_pct
    spread = get_spread_pct(instrument, price=price)
    if spread is None:
        spread = (get_spread_pips(instrument) * get_pip_value(instrument) / price
                  if price else 0.0)
    return abs(units) * spread * price * quote_to_usd * 0.5


def commission(instrument, units, price=1.0, quote_to_usd=1.0,
               venue="oanda", sides=1, cost_card=None):
    """Per-SIDE commission in USD (`sides=2` for an in-bar roll-flat round trip)."""
    if venue == "oanda":
        from pipeline_utils import get_commission
        return abs(units) * get_commission(instrument)
    entry = CTRADER_COMMISSION.get(instrument)
    if entry is None:
        card_row = _card_entry(instrument, cost_card)
        raw_comm = card_row.get('commission') if card_row else None
        if raw_comm and len(raw_comm) == 2:
            entry = (raw_comm[0], float(raw_comm[1]))
    if entry is None:
        return 0.0
    kind, rate = entry
    if kind == "per_base_unit":
        return abs(units) * rate * sides
    return abs(units) * price * quote_to_usd * rate * sides


def swap_charge(instrument, units, price, quote_to_usd, gap_days, crosses_rollover,
                tee_swap_free=False, roll_flat="off", swap_pct_override=None,
                cost_card=None):
    """USD cost of carrying `units` from this bar's close to the next bar's."""
    if tee_swap_free and instrument in TEE_SWAP_FREE:
        return 0.0
    days = gap_days
    if crosses_rollover and instrument in SWAP_SEVEN_DAY_PLUS_TRIPLE:
        days += 2
    pct_override = (swap_pct_override or {}).get(instrument)
    if pct_override is not None:
        return units * pct_override * price * quote_to_usd * days
    rate = SWAP_PER_UNIT_DAY.get(instrument)
    if rate is not None:
        return units * rate * days
    pct = SWAP_PCT_NOTIONAL_DAY.get(instrument)
    if pct is not None:
        return units * pct * price * days * quote_to_usd
    # Fallback to auto-captured live broker cost card (`ctrader_cost_card.json`)
    card_row = _card_entry(instrument, cost_card)
    if card_row:
        if card_row.get('swap_pct_notional_day') is not None:
            return units * float(card_row['swap_pct_notional_day']) * price * days * quote_to_usd
        if card_row.get('swap_per_unit_day_quote') is not None:
            fx = 1.0 if instrument.endswith('_USD') else quote_to_usd
            return units * float(card_row['swap_per_unit_day_quote']) * days * fx
    return 0.0
