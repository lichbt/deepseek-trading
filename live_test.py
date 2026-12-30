"""
Live Tester: Paper trading on Oanda practice account for validated strategies.
Entry point: python live_test.py <strategy_id>

Workflow:
1. Fetch strategy from database (must be 'passed' status)
2. Connect to Oanda streaming API for real-time prices
3. Build rolling DataFrame of recent candles
4. Generate signals and place orders
5. Track equity curve and update live metrics
6. Runs indefinitely until manually stopped
"""

import sys
import json
import argparse
import os
import re
from datetime import datetime, timedelta
from typing import Optional, Dict, List
import pandas as pd
import numpy as np
import requests
import time
import threading
import traceback

from pipeline_utils import (
    get_strategy_by_id,
    start_live_trading,
    update_live_metrics,
    update_live_signal,
    get_live_signals,
    save_live_state,
    load_live_state,
    compute_gt_score,
    _bars_per_year,
    compute_strategy_returns,
    get_price_decimals,
    init_db,
)
from data_fetcher import get_candles_date_range
import kelly_policy
from risk import (
    DrawdownCircuitBreaker,
    DrawdownLimits,
    compute_current_drawdown,
    compute_calmar_ratio,
    compute_ulcer_index,
)
from telegram_bot import notify_live_metrics, notify_drawdown_alert


# Oanda API configuration
OANDA_ACCOUNT_ID = os.getenv('OANDA_ACCOUNT_ID', '')
OANDA_API_TOKEN = os.getenv('OANDA_API_TOKEN', '')
OANDA_BASE_URL = 'https://api-fxpractice.oanda.com'
OANDA_STREAM_URL = 'https://stream-fxpractice.oanda.com'


# Configuration
ROLLING_WINDOW_SIZE = 500  # Keep 500 recent candles
# Poll cadence per timeframe — roughly half the bar duration, so a new bar is
# picked up promptly after it closes. A fixed hourly poll skipped every other
# M30 bar and lagged H1; daily/weekly are unchanged at hourly.
DEFAULT_POLL_INTERVAL = 3600
POLL_INTERVAL_BY_TF = {
    'M30':  900,    # 15 min  (bar = 30 min)
    'H1':  1800,    # 30 min  (bar = 1 h)
    'H4':  3600,    # 1 h     (bar = 4 h)
    'D':   3600,    # 1 h     (bar = 1 day)
    'W':   3600,    # 1 h     (bar = 1 week)
}
RISK_PER_TRADE = float(os.environ.get('RISK_PER_TRADE', '0.005'))
MAX_RISK_PER_TRADE = float(os.environ.get('MAX_RISK_PER_TRADE', '0.02'))
# Kelly constants come from kelly_policy so this book and fix_runner cannot drift
# apart; they previously held separate copies with nothing keeping them in sync.
# Re-exported under the original names so existing readers still work.
KELLY_ACTIVE_WINDOW = kelly_policy.ACTIVE_WINDOW  # last N ACTIVE trades on recent data
KELLY_MIN_TRADES = kelly_policy.MIN_TRADES        # below this there is no evidence
# Was 21 bars (~1 month), which left this book up to a month stale against
# fix_runner's every-pass recompute — the same sleeve could be sized 2x on one
# book and 0.5x on the other. The candle fetch is shared with the live GT-Score,
# so recomputing every bar costs nothing extra.
KELLY_RECOMPUTE = kelly_policy.RECOMPUTE_EVERY
PORTFOLIO_STATE_FILE = os.path.join(os.path.dirname(__file__), "portfolio_state.json")
DEFAULT_STOP_MULT = 2.0  # ATR multiplier for stop loss
# Max price drift (in ATRs) from the signal-bar close that a delayed entry will
# still accept. Daily orders fire at the 21:00 UTC bar close, which collides with
# OANDA's maintenance window (MARKET_HALTED); we retry on later polls but skip the
# fill if price has run more than this many ATRs — don't chase a moved market.
ENTRY_DRIFT_ATR = float(os.getenv('ENTRY_DRIFT_ATR', '1.0'))
# While an entry is pending (rejected at the bar close by OANDA's brief
# maintenance), poll this fast so it fills within minutes of reopen — near the
# signal-bar price the strategy was validated at — instead of a full poll_interval
# (1 h for daily) later, by which point drift often exceeds ENTRY_DRIFT_ATR and the
# trade is skipped. Only applies while an entry is pending.
PENDING_RETRY_INTERVAL = int(os.getenv('PENDING_RETRY_INTERVAL', '300'))  # 5 min
# Watchdog: kill the process if the main loop stops iterating, so the wrapper's
# restart loop can recover it.
#
# Why a THREAD and not a check inside the loop: the failure being defended
# against is a BLOCKING HANG, so the loop body never runs to do the checking.
# On 2026-07-11 usdchf i21 froze mid pending-entry retry and emitted nothing for
# TWELVE DAYS while its 24 siblings ran normally; it held USD_CHF long the whole
# time, and because the software stop is evaluated inside that same loop the
# position was effectively UNSTOPPED. Only a manual restart cleared it.
#
# Every requests call here carries a timeout and every sqlite connect has a
# bounded busy timeout, so neither can hang — but requests' `timeout` covers
# connect and read only, NOT DNS: getaddrinfo has no timeout and blocks
# indefinitely if the resolver wedges. That is unproven as the 07-11 cause (a
# 12-day-old hang leaves no trace) and this watchdog deliberately does not
# assume it — it recovers ANY cause of a stopped loop.
#
# Threshold is per-sleeve (3 x poll_interval) because poll cadence is
# timeframe-dependent; 3 gives a slow daily sleeve room for two transient
# failures before we treat silence as a hang.
STALL_TIMEOUT_POLLS = float(os.getenv('STALL_TIMEOUT_POLLS', '3'))
STALL_TIMEOUT_FLOOR = int(os.getenv('STALL_TIMEOUT_FLOOR', '900'))  # 15 min
STALL_CHECK_INTERVAL = int(os.getenv('STALL_CHECK_INTERVAL', '60'))
# Bound at import, before anything can patch time.sleep. The watchdog's own
# cadence must not depend on the main loop's sleep: tests drive run_loop by
# patching time.sleep to raise after one iteration, which would otherwise kill
# the watchdog thread too — and a watchdog that dies with the thing it watches
# is worse than none, because the log still says it armed.
_WATCHDOG_SLEEP = time.sleep


class TerminalOrderReject(RuntimeError):
    """A broker rejection that retrying can NEVER fix.

    The pending-entry path exists for MARKET_HALTED at the daily-close
    maintenance window: the order is good and the market is briefly shut, so
    re-sending it later fills. A malformed order is the opposite — it will be
    rejected identically forever, and queueing it pins the sleeve in the fast
    300s retry cadence sending a doomed order every five minutes.

    Seen live: ETH_USD sized to 3 decimals against OANDA's tradeUnitsPrecision
    of 2 was rejected UNITS_PRECISION_EXCEEDED 77 times over 7 hours on
    2026-07-31 while the prop book (which reads the venue's own specs) held the
    same short. Same defect class as the orphan sweep treating
    NO_POSITION_TO_REDUCE as transient: terminal read as retryable.
    """


# Rejections that indicate a MALFORMED order rather than a shut market. Kept
# deliberately narrow — anything unrecognised stays on the retry path, so an
# unknown-but-transient reason still self-heals. The cost of a wrong entry here
# is a silently skipped trade, so this list only grows on evidence.
TERMINAL_REJECT_REASONS = frozenset({
    'UNITS_PRECISION_EXCEEDED',
    'UNITS_LIMIT_EXCEEDED',
    'UNITS_MIMIMUM_NOT_MET',   # OANDA's spelling, not a typo here
    'UNITS_MINIMUM_NOT_MET',
    'INVALID_UNITS',
    'INSTRUMENT_NOT_TRADEABLE',
    'PRICE_PRECISION_EXCEEDED',
})


def _oanda_reject_reason(response) -> Optional[str]:
    """Pull rejectReason out of an OANDA error body. Never raises."""
    try:
        body = response.json()
    except Exception:
        return None
    for key in ('orderRejectTransaction', 'orderCancelTransaction'):
        txn = body.get(key)
        if isinstance(txn, dict) and txn.get('rejectReason'):
            return txn['rejectReason']
        if isinstance(txn, dict) and txn.get('reason'):
            return txn['reason']
    return body.get('errorCode')
MAX_WEIGHT_SCALE  = 3.0  # Cap on weight_scale to prevent runaway risk if
                         # portfolio.py writes bad weights (e.g. concentration
                         # of >3x equal-weight on one strategy)
# Live GT-Score is a TRAILING recomputation of the strategy over its last
# GT_ACTIVE_WINDOW active (in-position) bars on RECENT market data — a rolling
# walk-forward re-evaluation that answers "is the edge working now?". It is
# available immediately (no waiting for live fills to accumulate) and refreshed
# each update so it tracks the current regime, and — computed the same way as the
# validation WF score (per-bar returns, flats kept in the window) — it is directly
# comparable to walk_forward_gt_score. Windowing by ACTIVE-bar count (not the old
# 30 CALENDAR bars) means a selective sleeve (e.g. 8% in-market) and a busy one
# get a comparable, statistically-meaningful sample; the old calendar window left
# a selective sleeve <20 active bars → compute_gt_score's floor pinned it to 0.0.
GT_ACTIVE_WINDOW = 30       # score over the last N active (in-position) bars
GT_MIN_ACTIVE_TRADES = 20   # fewer than this in the lookback -> None (too few to score)
GT_LOOKBACK_DAYS = 1825     # ~5y of candles to fetch — enough to hold 20+ trades even
                            # for selective sleeves; the last N active bars are scored
UPDATE_INTERVAL = 86400  # Update metrics daily

# Per-instrument sizing constraints (from OANDA instrument specs).
# unit_precision: decimal places for order units (0 = whole units, 3 = 0.001 BTC etc.)
# min_units / max_units: OANDA hard limits
_INSTRUMENT_SIZING = {
    # VERIFIED against GET /v3/accounts/{id}/instruments on 2026-08-01 —
    # tradeUnitsPrecision / minimumTradeSize / maximumOrderUnits. Do NOT hand-edit:
    # ETH_USD and LTC_USD were both wrong here, and ETH's error was live-breaking
    # (precision 3 vs OANDA's 2, so every ETH order came back
    # UNITS_PRECISION_EXCEEDED and the sleeve could never trade on paper — 77
    # rejects over 7h on 2026-07-31 while the prop book held the same short).
    # tests/test_instrument_sizing.py revalidates this against the live API.
    'BTC_USD':  {'min_units': 0.001, 'max_units': 1000,      'unit_precision': 3},
    'ETH_USD':  {'min_units': 0.01,  'max_units': 10000,     'unit_precision': 2},
    'LTC_USD':  {'min_units': 0.01,  'max_units': 40000,     'unit_precision': 2},
    # All other instruments default to whole units with these bounds:
    '_default': {'min_units': 1,     'max_units': 100000000, 'unit_precision': 0},
}
# Practical per-instrument caps to prevent runaway sizing on practice account
_INSTRUMENT_MAX_NOTIONAL = {
    'BTC_USD':  1.0,     # max 1 BTC per trade
    'ETH_USD':  10.0,    # max 10 ETH per trade
    'LTC_USD':  100.0,   # max 100 LTC per trade
    'WTICO_USD': 5000,   # max 5000 barrels
    '_default': 50000,   # max 50k units for forex/metals
}


def _get_instrument_sizing(instrument: str) -> dict:
    """Return sizing config for an instrument, falling back to defaults."""
    return _INSTRUMENT_SIZING.get(instrument, _INSTRUMENT_SIZING['_default'])


def _load_portfolio_state(strategy_id: str, previous=None):
    """
    Load portfolio_state.json written by `portfolio.py --write`.

    Returns (weight_scale, corr_peers, decay_kelly_scale) where:
      weight_scale  — float multiplier for RISK_PER_TRADE
                      = portfolio_weight * n_strategies
                      (so equal-weight = 1.0, higher-weight = >1.0)
      corr_peers    — list of peer strategy_ids that are correlated with this one
                      (only the weaker side gets the haircut)

    `previous` makes this safe to call REPEATEDLY, not just at startup. Passing
    the sleeve's current triple switches every failure path from "fall back to
    the equal-weight default" to "keep what we have" — because on a refresh the
    default is not neutral, it is an increase for any sleeve held below 1.0x.

    First load (previous=None) keeps the original fallback: an absent sleeve
    sizes nominally at 1.0x, which is what lets an incubating sleeve trade on
    paper without appearing in the file.
    """
    try:
        with open(PORTFOLIO_STATE_FILE) as fh:
            state = json.load(fh)
        weights      = state.get("weights", {})
        n_strategies = state.get("n_strategies", 1) or 1
        if strategy_id in weights:
            own_weight = weights[strategy_id]
        elif previous is not None:
            # REFRESH that cannot see this sleeve — keep what we have.
            # weights.get(sid, 1.0/n) * n is EXACTLY 1.0, the equal-weight
            # baseline, which is right on a FIRST load (an incubating sleeve
            # sizes nominally) but is a silent RISK INCREASE on a refresh: a
            # sleeve deliberately held small (conviction 0.11 -> ~0.5x) would
            # jump to 1.0x because it dropped out of the file.
            return previous
        else:
            own_weight = 1.0 / n_strategies
        weight_scale = own_weight * n_strategies  # normalised so equal-weight = 1.0
        decay_kelly_scale = float(state.get("decay_kelly_scale", {}).get(strategy_id, 1.0))
        # Safety clamp: if weights don't sum to 1.0 (portfolio.py bug or stale
        # state file) weight_scale can balloon. Cap at MAX_WEIGHT_SCALE so risk
        # never exceeds 3× the baseline regardless of upstream state.
        weight_scale = max(0.0, min(MAX_WEIGHT_SCALE, weight_scale))

        # Collect peer IDs where THIS strategy is flagged as the weaker side
        corr_peers = []
        for pair in state.get("correlated_pairs", []):
            if pair.get("weaker") == strategy_id:
                peer = pair["b"] if pair["a"] == strategy_id else pair["a"]
                corr_peers.append(peer)
            elif strategy_id in (pair.get("a"), pair.get("b")):
                # Not the weak side — still track the peer for signal monitoring
                peer = pair["b"] if pair["a"] == strategy_id else pair["a"]
                corr_peers.append(peer)

        return float(weight_scale), list(set(corr_peers)), decay_kelly_scale
    except Exception:
        # A torn or unparseable read must never RAISE a live sleeve's size. On a
        # refresh, hold the last known-good values; only a first load may fall
        # back to the nominal baseline.
        if previous is not None:
            return previous
        return 1.0, [], 1.0


# ---------------------------------------------------------------------------
# Netting: multiple sleeves on ONE instrument.
# OANDA nets per instrument, so same-instrument sleeves collide — only the first
# to fire opens a trade and the rest adopt its net position (losing their own
# conviction sizing). With NETTING on, each sleeve tracks its OWN signed units
# and orders only ITS OWN delta; the broker holds the running sum, so a sleeve's
# exit removes only its own share, never another's. Stops become software (the
# netted position can't carry per-sleeve broker stops). Default OFF — flip with
# NETTING=1 after a watched cutover.
# ---------------------------------------------------------------------------
NETTING_ENABLED = os.environ.get('NETTING', '0') != '0'
_NETTING_DB = os.path.join(os.path.dirname(__file__), 'pipeline.db')


def netting_delta(own_units, target_units):
    """Signed units THIS sleeve must send so it moves own_units -> target_units.
    The broker is the running sum across sleeves, so a sleeve only ever orders
    its own change (a pure function, for the test)."""
    return float(target_units) - float(own_units)


# --- Prop-firm daily/total drawdown KILL SWITCH -----------------------------
# prop_guard.py (scheduled) writes trading_halt.flag when the account crosses a
# soft fraction of the daily-5% / total-10% limit. Every sleeve reads it before
# ordering: no NEW risk while halted, and (flatten mode) close open positions to
# stop an open drawdown from reaching the hard limit. The flag is only written
# when PROP_GUARD_HALT=1, so absent that env this is a permanent no-op.
_HALT_FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'trading_halt.flag')


def _read_trading_halt():
    """Return (halted: bool, flatten: bool). flatten=True means close open
    positions; False means block new entries only. Never raises."""
    try:
        if not os.path.exists(_HALT_FLAG):
            return False, False
        with open(_HALT_FLAG) as fh:
            d = json.load(fh)
        return True, bool(d.get('flatten', True))
    except Exception:
        # A present-but-unreadable flag = halt conservatively (block new risk).
        return os.path.exists(_HALT_FLAG), False


def halt_adjusted_target(desired_target, own_units, halted, flatten):
    """Pure: the units this sleeve should target given the kill switch.
    - not halted        -> desired (unchanged)
    - halted + flatten  -> 0 (close to flat)
    - halted, halt-only -> block OPEN/INCREASE/FLIP; allow HOLD or REDUCE."""
    dt = float(desired_target); own = float(own_units)
    if not halted:
        return dt
    if flatten:
        return 0.0
    if own == 0.0:                 # flat: block a fresh entry
        return 0.0
    if dt == 0.0:                  # allow exit to flat
        return 0.0
    if (dt > 0) != (own > 0):      # block a sign flip (that's a new position)
        return own
    if abs(dt) > abs(own):         # block increasing exposure
        return own
    return dt                      # allow reducing an existing position


def netting_position_from_units(own_units, tol: float = 1e-9) -> int:
    """Discrete position (-1/0/+1) implied by a sleeve's own_units. own_units is
    the real broker share, so on restart it overrides a drifted live_status
    current_position (broker is truth)."""
    if abs(float(own_units)) < tol:
        return 0
    return 1 if float(own_units) > 0 else -1


def _sleeve_units_schema(con):
    """CREATE-then-ALTER: the table predates stopped_signal/stopped_bar, and
    CREATE TABLE IF NOT EXISTS is a no-op on an existing DB, so the new columns
    have to be added separately or every deployed book keeps the old shape."""
    con.execute("CREATE TABLE IF NOT EXISTS sleeve_units(sleeve_id TEXT PRIMARY KEY, units REAL, stop REAL)")
    have = {r[1] for r in con.execute("PRAGMA table_info(sleeve_units)")}
    if 'stopped_signal' not in have:
        con.execute("ALTER TABLE sleeve_units ADD COLUMN stopped_signal INTEGER")
    if 'stopped_bar' not in have:
        con.execute("ALTER TABLE sleeve_units ADD COLUMN stopped_bar TEXT")


def _load_own_units(sleeve_id):
    """(own_units, stop_price), persisted across restarts — a netted sleeve can't
    recover its own share from the broker (the broker only knows the NET)."""
    import sqlite3
    try:
        con = sqlite3.connect(_NETTING_DB)
        _sleeve_units_schema(con)
        r = con.execute("SELECT units, stop FROM sleeve_units WHERE sleeve_id=?", (sleeve_id,)).fetchone()
        con.close()
        return (float(r[0]), r[1]) if r else (0.0, None)
    except Exception:
        return 0.0, None


def _save_own_units(sleeve_id, units, stop):
    import sqlite3
    try:
        con = sqlite3.connect(_NETTING_DB)
        _sleeve_units_schema(con)
        # Upsert only the two columns this owns. INSERT OR REPLACE would blank
        # stopped_signal/stopped_bar on every order — i.e. erase the stop-out
        # memory at exactly the moment the stop-out close is recorded.
        con.execute("INSERT INTO sleeve_units(sleeve_id, units, stop) VALUES (?,?,?) "
                    "ON CONFLICT(sleeve_id) DO UPDATE SET units=excluded.units, stop=excluded.stop",
                    (sleeve_id, float(units), stop))
        con.commit(); con.close()
    except Exception as e:
        print(f"  [netting] persist failed: {e}", flush=True)


def _load_stop_out(sleeve_id):
    """(stopped_signal, stopped_bar) — the signal in force when the software stop
    fired, and the bar it fired on. This is the memory live_test never had:
    prev_signal is RE-DERIVED from the candle series every bar (signals.iloc[-2]),
    so it happens to hold flat-until-the-signal-changes within one process and
    carries nothing at all across a restart. The startup 'align' then reads a
    stopped-out sleeve (signal -1, position 0) as a mid-position deploy and
    re-enters. Measured 2026-08-07 on the paper book: 5 software stops in the
    log history, 5 undone by the next restart's alignment — 100%.

    fix_runner does not have this bug because its signal lives in
    fix_runner_state.json and entries fire on a signal CHANGE; this is the same
    durable record for the netted book."""
    import sqlite3
    try:
        con = sqlite3.connect(_NETTING_DB)
        _sleeve_units_schema(con)
        r = con.execute("SELECT stopped_signal, stopped_bar FROM sleeve_units WHERE sleeve_id=?",
                        (sleeve_id,)).fetchone()
        con.close()
        if not r or r[0] is None:
            return None, None
        return int(r[0]), r[1]
    except Exception:
        return None, None


def _save_stop_out(sleeve_id, stopped_signal, stopped_bar):
    """Record (or, with stopped_signal=None, clear) the stop-out memory."""
    import sqlite3
    try:
        con = sqlite3.connect(_NETTING_DB)
        _sleeve_units_schema(con)
        con.execute("INSERT INTO sleeve_units(sleeve_id, units, stop, stopped_signal, stopped_bar) "
                    "VALUES (?,0.0,NULL,?,?) ON CONFLICT(sleeve_id) DO UPDATE SET "
                    "stopped_signal=excluded.stopped_signal, stopped_bar=excluded.stopped_bar",
                    (sleeve_id,
                     None if stopped_signal is None else int(stopped_signal),
                     None if stopped_bar is None else str(stopped_bar)))
        con.commit(); con.close()
    except Exception as e:
        print(f"  [netting] stop-out persist failed: {e}", flush=True)


def _record_sleeve_bar(sleeve_id, bar_time, position, bar_return, position_return,
                       price, own_units, quote_to_usd=1.0):
    """Append ONE bar of this sleeve's own performance. Never raises.

    Why this exists: live_status.equity_curve records self.account_equity — the
    WHOLE OANDA account balance — identically into every sleeve, so the hourly
    report showing the same figure for EUR_JPY, WHEAT_USD and BTC_USD alike is one
    balance copied N times, not N sleeve P&Ls. Worse, equity_curve is initialised
    to [] on startup and never loaded back, so each restart REPLACES the stored
    history with a short in-memory buffer. Per-sleeve return has therefore never
    been answerable.

    Two quantities are stored because they answer different questions:

      position_return  scale-free (position is -1/0/+1), so it is immune to Kelly,
                       correlation haircuts and cluster caps. This is the one
                       comparable to the reconstruction incubation.py builds from
                       the strategy's own code — i.e. "is it working as designed".
      sleeve_pnl       currency, own_units x price move. Answers "how much did it
                       make", but CONFLATES edge with sizing, so it must not be
                       used to judge whether a strategy still works.

    Append-only: the table refuses UPDATE/DELETE at the trigger level and
    UNIQUE(sleeve_id, bar_time) makes a replay after restart a silent no-op, so a
    restart can no longer truncate history the way equity_curve does.
    """
    import sqlite3
    try:
        con = sqlite3.connect(_NETTING_DB, timeout=30)
        con.execute("PRAGMA busy_timeout=30000")
        con.execute(
            "INSERT OR IGNORE INTO sleeve_equity "
            "(sleeve_id, bar_time, own_units, price, sleeve_pnl, position, "
            " bar_return, position_return, source, written_at) "
            "VALUES (?,?,?,?,?,?,?,?, 'live', ?)",
            (sleeve_id, str(bar_time), float(own_units), float(price),
             float(own_units) * float(bar_return) * float(price) * float(quote_to_usd),
             int(position), float(bar_return), float(position_return),
             datetime.utcnow().isoformat()))
        con.commit(); con.close()
    except Exception as e:
        # This runs inside the trading hot loop. A DB problem must never stop a
        # sleeve from trading — warn and carry on.
        print(f"  [sleeve_equity] record failed: {e}", flush=True)


def order_decision(latest_signal: int, prev_signal: int, current_position: int,
                   halted: bool, startup_pending: bool, stopped_signal=None):
    """Decide what the trading loop does with a freshly computed signal.

    Returns 'flip', 'align', or None.

    'flip'  — the signal changed on this bar: the normal trade path.
    'align' — FIRST successful evaluation after process start only: the
              strategy's signal disagrees with the actual broker position.
              Happens when a sleeve is deployed (or respawned) while its
              strategy is mid-position — no flip occurs for up to
              max_holding bars, so the sleeve silently diverges from its
              validation (2026-06-10 wheat finding: reconstruction short
              +4.3% while the live trader sat flat for 12 days).
    None    — no action. Crucially this includes the MID-RUN persistent-
              signal case where the position is flat because the ATR stop
              fired: the validated return stream models a fired stop as
              flat-until-the-signal-changes, so re-entering mid-run would
              diverge from validation.

    `stopped_signal` is the durable half of that same rule. Mid-run it is
    redundant (prev_signal, re-derived from the candles, already equals
    latest_signal on a persistent signal) — it exists for the RESTART, where
    prev_signal carries nothing and 'align' cannot otherwise tell a stopped-out
    sleeve from a sleeve deployed mid-position. While the strategy still says
    exactly what it said when the stop fired, there is no alignment to make:
    validation is flat there too. A real signal CHANGE still returns 'flip'
    first, so this never swallows a legitimate re-entry.
    """
    if latest_signal != prev_signal:
        return 'flip'
    if stopped_signal is not None and latest_signal == stopped_signal:
        return None
    if startup_pending and not halted and latest_signal != current_position:
        return 'align'
    return None


def stop_out_still_binding(signal_values, bar_times, stopped_signal, stopped_bar):
    """Is a recorded stop-out still binding, given the signal series since it fired?

    The memory says "flat until the signal changes". If the process was DOWN
    while the signal changed and changed back (-1 -> 0 -> -1), that middle bar
    is a genuine re-entry the sleeve must take, and suppressing it would trade
    one divergence from validation for another. The candle window (500 bars)
    covers the gap, so the answer is read off the series rather than assumed.

    Pure — no I/O. Returns False (not binding) when the stop-out bar predates the
    fetched window: unverifiable, and erring toward suppression would sit a
    sleeve out indefinitely on evidence we do not have.
    """
    if stopped_signal is None:
        return False
    if stopped_bar is None or len(bar_times) == 0:
        return True
    if stopped_bar < min(bar_times):
        return False
    for t, v in zip(bar_times, signal_values):
        if t > stopped_bar and int(v) != int(stopped_signal):
            return False
    return True


def entry_retry_decision(pending, current_bar_time, price_now, drift_atr):
    """Decide what to do with a PENDING order (entry OR exit) the broker
    rejected (e.g. MARKET_HALTED at the bar close). Pure — no I/O.

    Returns:
      'expire' — the bar has rolled; the daily signal is stale, drop it.
      'skip'   — price has drifted > drift_atr ATRs from the signal close;
                 don't chase a market that already moved.
      'retry'  — place now (fills if market reopened, re-rejects if still halted).
      'wait'   — nothing pending, or price not available yet; try next poll.

    Exits (signal==0) always retry — no drift/expiry. An open position must be
    closed regardless of price movement or bar boundaries.
    """
    if pending is None:
        return 'wait'
    if pending.get('signal') == 0:
        return 'retry'
    if current_bar_time != pending.get('bar_time'):
        return 'expire'
    if price_now is None:
        return 'wait'
    atr = pending.get('atr')
    if atr and abs(price_now - pending['signal_price']) > drift_atr * atr:
        return 'skip'
    return 'retry'


def _infer_archetype(code: str, declared: str = 'standard',
                     instrument2: Optional[str] = None) -> str:
    """Derive the strategy archetype from the columns the code actually
    references — mirrors auto_research._infer_archetype. The strategies table
    doesn't persist archetype, so the live runner needs to recover it from the
    code; otherwise inject_supplementary_data is skipped and a macro strategy
    KeyErrors on df['dxy'] (etc.) the moment it computes a signal.
    """
    from macro_fetcher import ALL_MACRO_COLS
    from supplementary_data import CALENDAR_COLS
    refs = set(re.findall(r'df\[["\'](\w+)["\']\]', code or ''))
    if refs & ALL_MACRO_COLS:
        return 'macro'
    if refs & CALENDAR_COLS:
        return 'calendar'
    if 'session' in refs:
        return 'session'
    if refs & {'event_impact', 'event_surprise', 'days_to_event', 'event_window'}:
        return 'news'
    if 'close_leg2' in refs or re.search(r'\bdf\.close_leg2\b', code or ''):
        return 'pair'
    if 'spread' in refs or re.search(r'\bdf\.spread\b', code or ''):
        has_i2 = (isinstance(instrument2, str)
                  and bool(instrument2.strip())
                  and instrument2.strip().lower() not in ('none', 'null', 'n/a'))
        return 'pair' if (declared == 'pair' or has_i2) else 'spread'
    if declared == 'pair':
        return 'standard'
    return declared or 'standard'


class LiveTrader:
    """Paper trader for a single validated strategy."""
    
    def __init__(self, strategy_id: str, instrument: str = 'EUR_USD'):
        """Initialize trader for strategy."""
        self.strategy_id = strategy_id
        self.instrument = instrument
        self.headers = {
            'Authorization': f'Bearer {OANDA_API_TOKEN}',
            'Content-Type': 'application/json',
        }
        
        # Fetch strategy
        strat = get_strategy_by_id(strategy_id)
        if not strat:
            raise ValueError(f'Strategy {strategy_id} not found')
        # 'incubating' belongs here (2026-08-03). run_paper_trading.sh selects
        # IN ('paper_trading','incubating') — an incubating sleeve is observe-only
        # on the PAPER book and withheld from the prop account, which is the whole
        # point of the phase. This guard was never updated when incubation was
        # added (74f03f8, 2026-07-29), and because no sleeve had ever been
        # incubated the gap stayed invisible until the first real use: the sleeve
        # spawned, raised here, and spawn_trader restarted it every 30s forever.
        # A crash loop places no orders, so it fails safe — but silently.
        _ALLOWED = ('passed', 'paper_trading', 'incubating')
        if strat['status'] not in _ALLOWED:
            raise ValueError(f'Strategy {strategy_id} status is {strat["status"]}, '
                             f'not one of {_ALLOWED}')
        
        self.code = strat['code']
        self.best_params = strat['best_params']
        self.rationale = strat['rationale']
        self.timeframe = strat.get('timeframe') or 'D'  # e.g. 'D', 'H4', 'H1'
        # Prefer persisted non-standard validator metadata; fall back to code
        # inference for legacy rows where the migration defaulted to standard.
        stored_archetype = strat.get('archetype')
        self.instrument2 = strat.get('instrument2')
        inferred_archetype = _infer_archetype(
            self.code, stored_archetype or 'standard', instrument2=self.instrument2
        )
        self.archetype = stored_archetype if stored_archetype and stored_archetype != 'standard' else inferred_archetype
        # Poll cadence matched to the timeframe so intraday bars aren't missed.
        self.poll_interval = POLL_INTERVAL_BY_TF.get(self.timeframe, DEFAULT_POLL_INTERVAL)

        # Load strategy function
        self.strategy_func = self._load_strategy_function()

        # Drawdown circuit breaker (halt at 20% drawdown, resume at 10%)
        limits = DrawdownLimits(max_drawdown_pct=0.20, recovery_threshold_pct=0.10)
        self.breaker = DrawdownCircuitBreaker(limits)

        # Trading state
        self.current_position = 0  # -1, 0, +1
        self.prev_signal = 0       # Signal from the previous completed bar
        self.entry_price = 0.0  # Most recent entry price
        self.equity_curve = []  # List of {date, equity} dicts
        self.account_equity = 100000  # Initial balance
        self.last_metric_update = datetime.utcnow()
        self.pnl_history = []  # Seeded from backtest (see _seed_kelly_history); drives Kelly
        self.halted = False  # True when drawdown circuit breaker has halted
        # Stop-out memory: the signal in force when the software stop last fired,
        # and the bar it fired on. Loaded from sleeve_units in run_loop; the
        # defaults keep the non-netting path (where the broker holds the stop)
        # working unchanged. See order_decision / _load_stop_out.
        self.stopped_signal = None
        self.stopped_bar = None

        # Portfolio awareness (from portfolio_state.json written by portfolio.py --write)
        self.weight_scale, self.corr_peers, self.decay_kelly_scale = _load_portfolio_state(strategy_id)

        # Kelly criterion: binary risk scaling based on rolling edge
        self.kelly_mult = 1.0
        self._kelly_bar_count = 0
        self._seed_kelly_history()

        # Crash recovery: load persisted state then reconcile with live broker
        self.oanda_trade_id = None  # set by _restore_and_reconcile or _place_order
        self._restore_and_reconcile()

        print(f"\n{'='*70}")
        print(f"Live Trader: {strategy_id}")
        print(f"Instrument: {instrument}  Timeframe: {self.timeframe}")
        print(f"Best Params: {self.best_params}")
        print(f"Rationale: {self.rationale}")
        if self.weight_scale != 1.0 or self.corr_peers or self.decay_kelly_scale != 1.0:
            print(f"Portfolio:  weight_scale={self.weight_scale:.2f}x  corr_peers={self.corr_peers}  decay_kelly={self.decay_kelly_scale:.2f}x")
        print(f"Kelly:     {self.kelly_mult:.1f}x  (from {len(self.pnl_history)} historical bars)")
        print(f"{'='*70}\n")
    
    def _load_strategy_function(self):
        """Dynamically load strategy function from code."""
        namespace = {}
        exec(self.code, namespace)
        if 'generate_signals' not in namespace:
            raise ValueError('Strategy code must define generate_signals(df, params)')
        return namespace['generate_signals']

    def _seed_kelly_history(self):
        """Seed pnl_history (drives only the calmar/ulcer/drawdown DISPLAY metrics now)
        and force a first Kelly recompute. Kelly itself no longer reads this seed — it
        recomputes on recent data via _recent_position_returns (see _update_kelly)."""
        try:
            end = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
            start = (datetime.utcnow() - timedelta(days=365)).strftime("%Y-%m-%d")
            df = get_candles_date_range(self.instrument, start, end,
                                        granularity=self.timeframe)
            df = df.reset_index(drop=True)
            df["date"] = pd.to_datetime(df["date"])
            if self.archetype and self.archetype != "standard":
                from supplementary_data import inject_supplementary_data
                df = inject_supplementary_data(
                    df, self.archetype, self.instrument, self.instrument2,
                    start, end, self.timeframe)
            sig = np.asarray(self.strategy_func(df, self.best_params)).astype(int)
            closes = df["close"].values
            n = min(len(sig), len(closes))
            for i in range(1, n):
                if sig[i - 1] != 0:
                    bar_ret = (closes[i] - closes[i - 1]) / closes[i - 1]
                    self.pnl_history.append(sig[i - 1] * bar_ret)
            self._update_kelly(force=True)
        except Exception as e:
            print(f"[Kelly] Seed failed ({e}) — starting with kelly_mult=1.0")

    def _refresh_portfolio_state(self):
        """Re-read portfolio_state.json so weight / correlation / decay changes take
        effect without a restart.

        Every failure path holds the CURRENT values rather than falling back to the
        1.0x baseline — see _load_portfolio_state. Announce changes, because a
        sleeve silently resizing itself is exactly the class of thing that should
        never be discovered from a P&L surprise.
        """
        prev = (self.weight_scale, self.corr_peers, self.decay_kelly_scale)
        ws, peers, dks = _load_portfolio_state(self.strategy_id, previous=prev)
        if abs(ws - self.weight_scale) > 1e-9 or abs(dks - self.decay_kelly_scale) > 1e-9:
            print(f"[Portfolio] refreshed: weight_scale {self.weight_scale:.3f} -> {ws:.3f}  "
                  f"decay_kelly {self.decay_kelly_scale:.2f} -> {dks:.2f}")
        if set(peers) != set(self.corr_peers):
            print(f"[Portfolio] corr_peers {sorted(self.corr_peers)} -> {sorted(peers)}")
        self.weight_scale, self.corr_peers, self.decay_kelly_scale = ws, peers, dks

    def _update_kelly(self, force=False):
        """Recompute the Kelly risk multiplier from the strategy's last
        KELLY_ACTIVE_WINDOW active trades on RECENT market data (rolling, current-
        regime edge). 2x on positive edge, 0.5x on negative.

        EVAL MODE (2026-07-14): ENABLED to pass The5ers faster — full Kelly on the
        cap3 book roughly doubles the pass rate (~60% vs ~30% in 60 days) at ~1.4%
        daily-5% breach risk and ~0% total-10% risk (block-bootstrap; cap3 keeps
        maxDD ~-5%). REVERT to `self.kelly_mult = 1.0` once FUNDED — the overlay adds
        no risk-adjusted value, it just trades DD budget for speed. Do NOT remove the
        portfolio cluster caps; they are what keep full Kelly under the 5% daily limit."""
        if not force:
            self._kelly_bar_count += 1
            if self._kelly_bar_count % KELLY_RECOMPUTE != 0:
                return
        if not kelly_policy.ENABLED:
            # _recent_position_returns is a candle fetch plus a full strategy
            # reconstruction. With the overlay off the answer is NEUTRAL whatever
            # it returns, so doing that work per sleeve per bar buys nothing.
            self.kelly_mult = kelly_policy.NEUTRAL
            return

        posret = self._recent_position_returns()
        if posret is None:
            # Keep the last value rather than adopting the policy's no-data FLOOR:
            # a transient fetch failure must not resize a sleeve mid-flight.
            print(f"[Kelly] recompute skipped (no data) — keeping mult={self.kelly_mult:.1f}x")
            return
        old = self.kelly_mult
        self.kelly_mult = kelly_policy.kelly_multiplier(posret)
        if self.kelly_mult != old:
            active = posret[posret != 0.0][-KELLY_ACTIVE_WINDOW:]
            print(f"[Kelly] Recomputed: mult={old:.1f}x → {self.kelly_mult:.1f}x "
                  f"({len(active)} active trades)")

    def _restore_and_reconcile(self):
        """Load DB state and verify against live OANDA position. Broker is truth."""
        saved       = load_live_state(self.strategy_id)
        if NETTING_ENABLED:
            # The broker only knows the per-instrument NET, not this sleeve's
            # share, so a netted sleeve can't reconcile from the broker (same
            # reason the loop skips _reconcile_with_broker). Trust persisted
            # state + own_units; a flat sleeve must NOT adopt a same-instrument
            # peer's netted position.
            self.current_position = saved['current_position']
            self.entry_price      = saved['entry_price'] or 0.0
            self.prev_signal      = saved['prev_signal']
            self.oanda_trade_id   = None
            _raw = saved['last_bar_time']
            try:
                self.last_bar_time = pd.to_datetime(_raw) if _raw else None
            except Exception:
                self.last_bar_time = None
            self.own_units, self.stop_price = _load_own_units(self.strategy_id)
            # own_units is the real broker share; if live_status drifted out of
            # sync (e.g. a crash between _save_own_units and save_live_state),
            # trust own_units' sign and repair live_status.
            implied = netting_position_from_units(self.own_units)
            if implied != self.current_position:
                print(f"[Recovery] {self.strategy_id}: live_status pos={self.current_position} "
                      f"!= own_units->{implied} — trusting own_units (broker share)", flush=True)
                self.current_position = implied
                if implied == 0:
                    self.entry_price = 0.0
                self._mirror_live_status()
            print(f"[Recovery] {self.strategy_id}: netting pos={self.current_position} "
                  f"own_units={self.own_units}", flush=True)
            return
        db_pos      = saved['current_position']
        db_price    = saved['entry_price'] or 0.0
        # last_bar_time is stored as an ISO string; coerce to Timestamp so the
        # main-loop comparison `last_bar_time != current_bar_time` (which is a
        # pandas Timestamp) doesn't always read as "new bar" on the first tick
        # after restart and re-evaluate the same bar.
        _raw_bar = saved['last_bar_time']
        if _raw_bar:
            try:
                db_bar = pd.to_datetime(_raw_bar)
            except Exception:
                db_bar = None
        else:
            db_bar = None
        db_prev_sig = saved['prev_signal']
        db_trade_id = saved['oanda_trade_id']

        # Prefer direct trade lookup if we have an ID — single precise API call
        broker_pos   = 0
        broker_price = 0.0
        trade_id_ok  = False
        if db_trade_id:
            try:
                url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/trades/{db_trade_id}'
                r = requests.get(url, headers=self.headers, timeout=5)
                if r.status_code == 200:
                    trade = r.json().get('trade', {})
                    if trade.get('state') == 'OPEN':
                        cu = int(float(trade.get('currentUnits', 0)))
                        broker_pos   = 1 if cu > 0 else (-1 if cu < 0 else 0)
                        broker_price = float(trade.get('price', 0.0))
                    # CLOSED → broker_pos stays 0
                    trade_id_ok = True
                elif r.status_code == 404:
                    trade_id_ok = True  # definitive: trade is gone
            except Exception as e:
                print(f"[Recovery] Trade lookup failed: {e} — scanning positions", flush=True)

        # Fallback: scan all account positions
        if not trade_id_ok:
            try:
                summary = self._get_account_summary()
                for p in summary.get('positions', []):
                    if p['instrument'] == self.instrument:
                        cu = (int(float(p['long']['units'])) +
                              int(float(p['short']['units'])))
                        broker_pos = 1 if cu > 0 else (-1 if cu < 0 else 0)
            except Exception as e:
                print(f"[Recovery] Broker query failed: {e} — trusting DB state", flush=True)
                broker_pos = db_pos

        # Apply reconciliation
        if db_pos == broker_pos:
            self.current_position = db_pos
            self.entry_price      = broker_price if broker_price else db_price
            self.last_bar_time    = db_bar
            self.prev_signal      = db_prev_sig
            self.oanda_trade_id   = db_trade_id if db_pos != 0 else None
            label = f"pos={db_pos} @ {self.entry_price:.5f}" if db_pos != 0 else "flat"
            print(f"[Recovery] {self.strategy_id}: {label}", flush=True)

        elif db_pos == 0 and broker_pos != 0:
            # Crashed right after order sent, before DB write — adopt broker state
            print(f"[Recovery] WARNING: broker holds pos={broker_pos} but DB says flat "
                  f"— adopting broker state for {self.strategy_id}", flush=True)
            self.current_position = broker_pos
            self.entry_price      = broker_price
            self.last_bar_time    = db_bar
            self.prev_signal      = broker_pos
            self.oanda_trade_id   = db_trade_id
            save_live_state(self.strategy_id, broker_pos, broker_price,
                            db_bar, broker_pos, db_trade_id)

        else:
            # DB says position but broker is flat — SL/TP hit while process was down
            print(f"[Recovery] WARNING: DB says pos={db_pos} but broker is flat "
                  f"— resetting {self.strategy_id} to flat", flush=True)
            self.current_position = 0
            self.entry_price      = 0.0
            self.prev_signal      = 0
            self.last_bar_time    = db_bar
            self.oanda_trade_id   = None
            save_live_state(self.strategy_id, 0, 0.0, db_bar, 0, None)

    # OANDA pairs used to convert non-USD quote currencies to USD.
    # invert=True  → rate = 1 / mid(pair)     (e.g. JPY uses 1/USD_JPY)
    # invert=False → rate =     mid(pair)     (e.g. GBP uses GBP_USD)
    _QUOTE_TO_USD_PAIR = {
        'JPY': ('USD_JPY', True,  1.0 / 150.0),
        'CHF': ('USD_CHF', True,  1.0 / 0.91),
        'CAD': ('USD_CAD', True,  1.0 / 1.37),
        'HKD': ('USD_HKD', True,  1.0 / 7.80),
        'SGD': ('USD_SGD', True,  1.0 / 1.34),
        'EUR': ('EUR_USD', False, 1.08),
        'GBP': ('GBP_USD', False, 1.25),
        'AUD': ('AUD_USD', False, 0.66),
        'NZD': ('NZD_USD', False, 0.59),
    }

    def _quote_to_usd_rate(self) -> float:
        """
        Return the value of 1 unit of the instrument's quote currency in USD.

        Without this conversion, position sizing for non-USD-quoted pairs is
        off by the FX rate (e.g. GBP_JPY sized in JPY would be 145× too
        small, EUR_GBP sized in GBP would be ~25% too large).

        For USD-quoted pairs: 1.0
        For pairs in _QUOTE_TO_USD_PAIR: fetch live mid-price, invert if needed.
        For anything else: 1.0 (conservative — better undersized than blowing up).
        """
        parts = self.instrument.split('_')
        if len(parts) < 2:
            return 1.0
        quote = parts[1].upper()
        if quote == 'USD':
            return 1.0

        info = self._QUOTE_TO_USD_PAIR.get(quote)
        if info is None:
            return 1.0
        pair, invert, fallback_rate = info

        try:
            url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/pricing'
            r = requests.get(url, headers=self.headers,
                             params={'instruments': pair}, timeout=5)
            r.raise_for_status()
            prices = r.json().get('prices', [])
            if prices:
                bid = float(prices[0]['bids'][0]['price'])
                ask = float(prices[0]['asks'][0]['price'])
                mid = (bid + ask) / 2.0
                return 1.0 / mid if invert else mid
        except Exception as e:
            print(f"  [Sizing] Could not fetch {pair} rate: {e} — using fallback")
        return fallback_rate

    def _get_current_price(self) -> Optional[float]:
        """Live mid price for this instrument, for the entry-drift check.
        Returns None on failure (caller waits and retries on the next poll)."""
        try:
            url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/pricing'
            r = requests.get(url, headers=self.headers,
                             params={'instruments': self.instrument}, timeout=5)
            r.raise_for_status()
            prices = r.json().get('prices', [])
            if prices:
                bid = float(prices[0]['bids'][0]['price'])
                ask = float(prices[0]['asks'][0]['price'])
                return (bid + ask) / 2.0
        except Exception as e:
            print(f"  [drift-check] price fetch failed: {e}")
        return None

    def _compute_position_size(self, atr: Optional[float], corr_scale: float = 1.0) -> float:
        """
        Percent-risk sizing: conviction × Kelly → effective risk per trade.

        risk = equity * min(RISK_PER_TRADE * weight_scale * corr_scale * kelly_mult,
                            MAX_RISK_PER_TRADE)
        units = risk / (stop_mult * atr * quote_to_usd_rate)
        """
        sizing = _get_instrument_sizing(self.instrument)
        min_u = sizing['min_units']
        max_u = _INSTRUMENT_MAX_NOTIONAL.get(self.instrument,
                _INSTRUMENT_MAX_NOTIONAL['_default'])

        # NaN passes through `<= 0` (NaN comparisons return False), so check
        # explicitly. Happens when atr_window > rolling candle history.
        if atr is None or pd.isna(atr) or atr <= 0:
            return min_u
        stop_mult = self.best_params.get('stop_mult', DEFAULT_STOP_MULT)
        stop_distance = stop_mult * atr
        if stop_distance <= 0 or pd.isna(stop_distance):
            return min_u

        # Convert stop_distance from quote currency to USD
        stop_distance_usd = stop_distance * self._quote_to_usd_rate()

        effective_risk = min(RISK_PER_TRADE * self.weight_scale * corr_scale * self.kelly_mult * self.decay_kelly_scale,
                             MAX_RISK_PER_TRADE)
        risk_amount = self.account_equity * effective_risk
        units = risk_amount / stop_distance_usd
        return float(np.clip(units, min_u, max_u))

    def _compute_stop_loss(self, direction: int, entry_price: float, atr: Optional[float]) -> Optional[float]:
        """Compute ATR-based stop loss from entry."""
        if atr is None or pd.isna(atr) or atr <= 0 or entry_price <= 0:
            return None
        stop_mult = self.best_params.get('stop_mult', DEFAULT_STOP_MULT)
        if direction == 1:
            return entry_price - stop_mult * atr
        if direction == -1:
            return entry_price + stop_mult * atr
        return None

    def _get_account_summary(self) -> Dict:
        """Fetch current account details from Oanda.

        Uses NAV (= balance + unrealizedPL), not balance, so position sizing
        reflects true equity while a trade is open. balance only changes on
        trade close, so using it leaves account_equity stale by the entire
        open P&L between entry and exit.
        """
        try:
            url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}'
            response = requests.get(url, headers=self.headers, timeout=5)
            response.raise_for_status()
            data = response.json()
            account = data['account']
            # Prefer NAV when present; fall back to balance for any account
            # response that omits it (shouldn't happen with v3 but defensive).
            equity = float(account.get('NAV', account.get('balance', 0.0)))
            return {
                'equity': equity,
                'positions': account.get('positions') or [],
            }
        except Exception as e:
            print(f"  Warning: Could not fetch account: {e}")
            return {'equity': self.account_equity, 'positions': []}

    def _get_current_units(self) -> float:
        """Get absolute open units for current instrument (float to support fractional crypto)."""
        min_u = _get_instrument_sizing(self.instrument)['min_units']
        account_info = self._get_account_summary()
        for pos in account_info.get('positions', []):
            if pos.get('instrument') == self.instrument:
                long_units  = float(pos.get('long',  {}).get('units', 0) or 0)
                short_units = float(pos.get('short', {}).get('units', 0) or 0)
                net_units = long_units + short_units
                return abs(net_units) if net_units != 0 else min_u
        return min_u

    def _get_corr_scale(self, signal: int) -> float:
        """
        Return 0.5 if any correlated peer strategy is currently positioned in the
        same direction as `signal`, otherwise 1.0.

        Reads current_signal from live_status table in the DB (written by each
        trader after every signal flip via update_live_signal).
        """
        if not self.corr_peers or signal == 0:
            return 1.0
        try:
            peer_signals = get_live_signals(self.corr_peers)
            same_direction = [p for p, s in peer_signals.items() if s == signal]
            if same_direction:
                print(f"  [Portfolio] Corr conflict: {same_direction} also {signal:+d} → halving size")
                return 0.5
        except Exception as e:
            print(f"  [Portfolio] Corr check failed (using full size): {e}")
        return 1.0

    def _place_order(self, signal: int, entry_price: float, atr: Optional[float]):
        """Place market order with percent-risk sizing, portfolio weight, and correlation haircut."""
        # Cleared on every attempt; set only by a TerminalOrderReject below. The
        # callers read it to decide whether a failure is worth retrying.
        self._last_order_terminal = False
        if NETTING_ENABLED:
            return self._place_order_netting(signal, entry_price, atr)
        if signal == self.current_position:
            return True

        # Close existing position
        if self.current_position != 0:
            try:
                # Fetch live open units from account
                open_units = self._get_current_units()
                closing_units = -self.current_position * open_units
                self._execute_order(closing_units, f'close_{self.strategy_id}', stop_loss=None)
                self.current_position = 0
                self.entry_price = 0.0
                self.oanda_trade_id = None
            except Exception as e:
                # The close may have succeeded at the broker even if response
                # parsing failed locally — reconcile so we don't double-trade
                # on the next iteration.
                print(f"  Error closing position: {e}")
                self._reconcile_with_broker()
                return False

        # Kill switch: block a new open when prop_guard has halted trading (the
        # close above already ran, so a flatten is honoured; a halt-only just
        # skips the entry). Non-netting position is -1/0/+1 -> own=0 here.
        halted, flatten = _read_trading_halt()
        if halted and signal != 0 and halt_adjusted_target(signal, 0, halted, flatten) == 0:
            print(f"[{datetime.now().isoformat()}] ⛔ PROP-HALT: skipping new "
                  f"{signal:+d} entry", flush=True)
            signal = 0

        # Open new position
        if signal != 0:
            corr_scale = self._get_corr_scale(signal)
            units = self._compute_position_size(atr, corr_scale=corr_scale)
            stop_loss = self._compute_stop_loss(signal, entry_price, atr)
            try:
                trade_id = self._execute_order(units=signal * units, comment=f'{self.strategy_id}', stop_loss=stop_loss)
                self.current_position = signal
                self.entry_price = entry_price
                self.oanda_trade_id = trade_id
                sl_str = f" (SL: {stop_loss:.5f})" if stop_loss else " (no SL)"
                scale_str = f"  wt={self.weight_scale:.2f}x corr={corr_scale:.1f}x" if (self.weight_scale != 1.0 or corr_scale != 1.0) else ""
                print(f"[{datetime.now().isoformat()}] Entered {signal:+d} position, size={units} trade_id={trade_id}{sl_str}{scale_str}")
            except Exception as e:
                # POST might have succeeded before the exception — query broker
                # to find out whether a position was actually opened, and adopt
                # whatever state is real instead of optimistically setting flat.
                print(f"  Error opening position: {e}")
                self.current_position = 0
                self.entry_price = 0.0
                self.oanda_trade_id = None
                self._reconcile_with_broker()

        # Persist state immediately after any order so a crash doesn't lose it
        save_live_state(
            self.strategy_id,
            self.current_position,
            self.entry_price,
            getattr(self, 'last_bar_time', None),
            self.prev_signal,
            self.oanda_trade_id,
        )
        # True iff we ended in the position we wanted. False when an open was
        # rejected (e.g. MARKET_HALTED) — the caller keeps the entry pending.
        return self.current_position == signal

    def _place_order_netting(self, signal: int, entry_price: float, atr) -> bool:
        """NETTING mode: send only THIS sleeve's delta; the broker accumulates the
        per-instrument net. No broker stop (software stop is checked per bar in
        the loop). own_units/stop_price persist so they survive restart."""
        target_units = 0.0
        stop = None
        if signal != 0:
            corr_scale = self._get_corr_scale(signal)
            size = self._compute_position_size(atr, corr_scale=corr_scale)
            target_units = signal * size
            stop = self._compute_stop_loss(signal, entry_price, atr)
        own = getattr(self, 'own_units', 0.0)
        # Kill switch: prop_guard halted trading (approaching a DD limit). Block
        # new/increased risk, or flatten, before computing the delta.
        halted, flatten = _read_trading_halt()
        if halted:
            adj = halt_adjusted_target(target_units, own, halted, flatten)
            if adj != target_units:
                print(f"[{datetime.now().isoformat()}] ⛔ PROP-HALT "
                      f"({'flatten' if flatten else 'no-new-entry'}): "
                      f"target {target_units:+.4f} -> {adj:+.4f}", flush=True)
                target_units = adj
                signal = netting_position_from_units(target_units)
                if signal == 0:
                    stop = None
        delta = netting_delta(own, target_units)
        if abs(delta) < 1e-9:
            self.current_position = signal
            if signal == 0:
                self.entry_price = 0.0
            self._mirror_live_status()   # already at target, but keep live_status in sync
            return True
        try:
            self._execute_order(units=delta, comment=f'net_{self.strategy_id}', stop_loss=None)
        except TerminalOrderReject as e:
            # Do NOT queue for retry: re-sending is guaranteed to fail identically.
            self._last_order_terminal = True
            print(f"  TERMINAL reject (netting) Δ{delta:+.4f}: {e} — NOT retrying; "
                  f"sleeve stays flat until the order can be built correctly.", flush=True)
            return False
        except Exception as e:
            print(f"  Error (netting) sending Δ{delta:+.4f}: {e}", flush=True)
            return False   # own_units unchanged -> pending-entry retry re-sends
        self.own_units = target_units
        self.current_position = signal
        self.entry_price = entry_price if signal != 0 else 0.0
        self.stop_price = stop
        _save_own_units(self.strategy_id, self.own_units, self.stop_price)
        self._mirror_live_status()       # keep live_status (what reports/restart read) in sync
        print(f"[{datetime.now().isoformat()}] Netting Δ{delta:+.4f} -> own_units={self.own_units:+.4f} sig={signal:+d}", flush=True)
        return True

    def _mirror_live_status(self):
        """Netting persists own_units separately (sleeve_units); mirror the discrete
        position into live_status so the status reports/restart read matches the real
        broker share. The non-netting path already saves via execute_signal."""
        try:
            save_live_state(
                self.strategy_id, self.current_position, self.entry_price,
                getattr(self, 'last_bar_time', None), self.prev_signal, None,
            )
        except Exception as e:
            print(f"  [netting] live_status mirror failed: {e}", flush=True)

    def _execute_order(self, units: float, comment: str, stop_loss: float = None) -> Optional[str]:
        """Execute market order via Oanda API.

        Returns OANDA trade ID if a new trade was opened (None for close
        orders that just zero out an existing position).

        Raises RuntimeError if OANDA cancels the order outright.

        Also emits a loud warning if a stop-loss was requested but rejected —
        in that case the trade still filled, leaving an unprotected position.
        """
        url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/orders'

        # Determine exact instrument precision from central map
        decimals = get_price_decimals(self.instrument)

        # Format units with correct decimal precision for this instrument
        unit_precision = _get_instrument_sizing(self.instrument)['unit_precision']
        units_str = f'{units:.{unit_precision}f}'

        order = {
            'instrument': self.instrument,
            'units': units_str,   # OANDA requires string units
            'type': 'MARKET',
            'timeInForce': 'FOK',
            'positionFill': 'DEFAULT',
            'tradeClientExtensions': {
                'comment': comment,
            },
        }
        # Only include optional fields when they have values (OANDA rejects null)
        if stop_loss is not None:
            order['stopLossOnFill'] = {'price': f'{stop_loss:.{decimals}f}'}

        payload = {'order': order}

        response = requests.post(url, headers=self.headers, json=payload, timeout=5)
        try:
            response.raise_for_status()
        except Exception:
            print(f"  Order error detail: {response.text[:400]}")
            reason = _oanda_reject_reason(response)
            if reason in TERMINAL_REJECT_REASONS:
                raise TerminalOrderReject(
                    f'{reason} (units={units_str}) — order is malformed, not retryable')
            raise

        # Parse trade ID from fill response (present only when a new trade was opened)
        data     = response.json()
        fill_txn = data.get('orderFillTransaction', {})
        opened   = fill_txn.get('tradeOpened', {})
        trade_id = opened.get('tradeID')  # None for close orders or cancelled FOK orders

        # Detect FOK cancellation (market closed / no liquidity) — order not filled
        if trade_id is None and data.get('orderCancelTransaction'):
            reason = data['orderCancelTransaction'].get('reason', 'UNKNOWN')
            raise RuntimeError(f'Order cancelled by OANDA (reason={reason}) — market may be closed')

        # Detect SL rejection: order filled but the dependent stopLoss did NOT.
        # This leaves an open position with no protective stop — operator must know.
        if stop_loss is not None and data.get('stopLossOrderRejectTransaction'):
            sl_reject = data['stopLossOrderRejectTransaction']
            reason = sl_reject.get('reason', 'UNKNOWN')
            print(f"  [WARN] Stop-loss REJECTED by OANDA (reason={reason}) — "
                  f"position open WITHOUT stop loss! trade_id={trade_id}", flush=True)
            try:
                from telegram_bot import notify
                notify(
                    f'⚠️ <b>SL REJECTED</b> for {self.strategy_id}\n'
                    f'Instrument: {self.instrument}  trade_id={trade_id}\n'
                    f'Reason: {reason}\n'
                    f'<b>Position is open without a stop loss.</b>'
                )
            except Exception:
                pass

        return trade_id

    def _reconcile_with_broker(self):
        """Re-query the broker and adopt its position as truth.

        Called after any order-path exception so a half-completed order
        (POST succeeded but response parsing failed, or close errored after
        the trade actually closed) can't leave local state out of sync.
        """
        try:
            summary = self._get_account_summary()
        except Exception as e:
            print(f"  [Reconcile] Broker query failed: {e} — keeping local state", flush=True)
            return

        broker_pos = 0
        for p in summary.get('positions', []):
            if p.get('instrument') == self.instrument:
                long_u  = float((p.get('long')  or {}).get('units', 0) or 0)
                short_u = float((p.get('short') or {}).get('units', 0) or 0)
                cu = long_u + short_u
                broker_pos = 1 if cu > 0 else (-1 if cu < 0 else 0)
                break

        if broker_pos != self.current_position:
            print(f"  [Reconcile] local={self.current_position} broker={broker_pos} — "
                  f"adopting broker state", flush=True)
            self.current_position = broker_pos
            if broker_pos == 0:
                self.entry_price = 0.0
                self.oanda_trade_id = None
            try:
                save_live_state(
                    self.strategy_id,
                    self.current_position,
                    self.entry_price,
                    getattr(self, 'last_bar_time', None),
                    self.prev_signal,
                    self.oanda_trade_id,
                )
            except Exception as e:
                print(f"  [Reconcile] save_live_state failed: {e}", flush=True)
    
    def _fetch_candles(self, since_time: Optional[str] = None) -> pd.DataFrame:
        """Fetch recent candles from Oanda using the strategy's timeframe."""
        params = {
            'granularity': self.timeframe,
            'price': 'M',
            'count': ROLLING_WINDOW_SIZE,
        }
        
        if since_time:
            params['from'] = since_time
        
        url = f'{OANDA_BASE_URL}/v3/instruments/{self.instrument}/candles'
        
        try:
            response = requests.get(url, headers=self.headers, params=params, timeout=5)
            response.raise_for_status()
        except Exception as e:
            raise Exception(f'Candle fetch error: {e}')
        
        data = response.json()
        candles = data.get('candles', [])
        
        if not candles:
            return pd.DataFrame(columns=['date', 'open', 'high', 'low', 'close'])
        
        rows = []
        for candle in candles:
            if candle.get('complete', True):
                rows.append({
                    'date': candle['time'],
                    'open': float(candle['mid']['o']),
                    'high': float(candle['mid']['h']),
                    'low': float(candle['mid']['l']),
                    'close': float(candle['mid']['c']),
                })
        
        df = pd.DataFrame(rows)
        df['date'] = pd.to_datetime(df['date'])
        return df.sort_values('date').reset_index(drop=True)
    
    def _update_metrics(self, force: bool = False):
        """Update live metrics in database."""
        now = datetime.utcnow()
        
        if not force and (now - self.last_metric_update).total_seconds() < UPDATE_INTERVAL:
            return
        
        try:
            # Trailing GT-Score: recompute the strategy over its last
            # GT_ACTIVE_WINDOW active bars on recent data (rolling WF re-eval;
            # immediate, current-regime, WF-comparable). None only if the lookback
            # holds fewer than GT_MIN_ACTIVE_TRADES trades.
            current_score = self._compute_live_gt_score()
            
            # Update equity curve
            account_info = self._get_account_summary()
            self.account_equity = account_info['equity']
            
            self.equity_curve.append({
                'date': now.isoformat(),
                'equity': self.account_equity,
            })
            
            # Trim to avoid huge JSON
            if len(self.equity_curve) > 365:
                self.equity_curve = self.equity_curve[-365:]
            
            # Compute additional risk metrics
            if len(self.pnl_history) >= 10:
                returns_series = pd.Series(self.pnl_history)
                calmar = compute_calmar_ratio(
                    returns_series,
                    periods_per_year=_bars_per_year(self.timeframe),
                )
                ulcer = compute_ulcer_index(returns_series)
                current_drawdown = compute_current_drawdown(returns_series)
            else:
                calmar = 0.0
                ulcer = 0.0
                current_drawdown = 0.0

            update_live_metrics(self.strategy_id, self.equity_curve, current_score)
            self.last_metric_update = now

            notify_live_metrics(self.strategy_id, self.account_equity,
                                current_score, self.current_position)

            gt_str = f"{current_score:.4f}" if current_score is not None else "insufficient"
            print(f"[{now.isoformat()}] Metrics: equity={self.account_equity:.2f}, "
                  f"GT-Score={gt_str}, Calmar={calmar:.2f}, "
                  f"Ulcer={ulcer:.2f}, Drawdown={current_drawdown:.2%}")

        except Exception as e:
            print(f"  Warning: Could not update metrics: {e}")

    def _recent_position_returns(self):
        """Per-bar position returns (flats -> 0.0) from the strategy applied to
        RECENT market data (GT_LOOKBACK_DAYS). Shared by the live GT-Score and Kelly
        so BOTH read the current regime instead of the backtest seed. Same per-bar
        convention as the validation WF score. Returns a numpy array (possibly all
        zeros) or None on fetch/signal error."""
        try:
            end = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
            start_d = (datetime.utcnow() - timedelta(days=GT_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
            df = get_candles_date_range(self.instrument, start_d, end,
                                        granularity=self.timeframe)
            df = df.reset_index(drop=True)
            df["date"] = pd.to_datetime(df["date"])
            if self.archetype and self.archetype != "standard":
                from supplementary_data import inject_supplementary_data
                df = inject_supplementary_data(df, self.archetype, self.instrument,
                                               self.instrument2, start_d, end, self.timeframe)
            sig = np.asarray(self.strategy_func(df, self.best_params)).astype(float)
            closes = df["close"].values
            n = min(len(sig), len(closes))
            posret = np.zeros(n)
            for i in range(1, n):
                if sig[i - 1] != 0:
                    posret[i] = sig[i - 1] * (closes[i] - closes[i - 1]) / closes[i - 1]
            return posret
        except Exception as e:
            print(f"  Warning: recent-return recompute failed: {e}")
            return None

    def _compute_live_gt_score(self):
        """Trailing GT-Score: recompute the strategy over its last GT_ACTIVE_WINDOW
        active bars on RECENT market data (rolling walk-forward re-evaluation).
        Available immediately — no waiting for live fills to accumulate — and
        refreshed each update so it tracks the current regime. Computed the same
        way as the validation WF score (per-bar position returns, flats kept in the
        window so volatility is deflated identically), so it is directly comparable
        to walk_forward_gt_score. Returns None only if the lookback holds fewer than
        GT_MIN_ACTIVE_TRADES trades (too few to score)."""
        posret = self._recent_position_returns()
        if posret is None:
            return None
        active_idx = np.flatnonzero(posret)
        if len(active_idx) < GT_MIN_ACTIVE_TRADES:
            return None
        start = active_idx[-GT_ACTIVE_WINDOW] if len(active_idx) >= GT_ACTIVE_WINDOW else active_idx[0]
        return compute_gt_score(pd.Series(posret[start:]), granularity=self.timeframe)

    def _start_stall_watchdog(self):
        """Kill the process if the main loop stops iterating (see STALL_TIMEOUT_*).

        The main loop stamps self._heartbeat once per iteration; this thread only
        reads it. os._exit is deliberate over sys.exit/raise: the main thread is
        by definition stuck in an uninterruptible call, so nothing short of an
        immediate process exit gets us out — and the wrapper's restart loop is
        what actually recovers the sleeve.
        """
        limit = max(STALL_TIMEOUT_POLLS * self.poll_interval, STALL_TIMEOUT_FLOOR)

        def _watch():
            while True:
                _WATCHDOG_SLEEP(STALL_CHECK_INTERVAL)
                last = getattr(self, '_heartbeat', None)
                if last is None:
                    continue
                idle = time.monotonic() - last
                if idle > limit:
                    # Print BEFORE exiting and flush explicitly — os._exit skips
                    # interpreter cleanup, so a buffered message would be lost and
                    # the restart would look as unexplained as the stall it fixes.
                    print(f"\n[{datetime.now().isoformat()}] STALL WATCHDOG: main loop "
                          f"has not iterated for {idle:.0f}s (limit {limit:.0f}s) — "
                          f"exiting so the wrapper restarts this sleeve.", flush=True)
                    sys.stdout.flush()
                    sys.stderr.flush()
                    os._exit(1)

        threading.Thread(target=_watch, daemon=True,
                         name=f'stall-watchdog-{self.strategy_id}').start()
        print(f"[watchdog] stall timeout {limit:.0f}s "
              f"(checked every {STALL_CHECK_INTERVAL}s)", flush=True)

    def run_loop(self):
        """Main trading loop."""
        print(f"Starting live trading loop ({self.timeframe} bars, "
              f"polling every {self.poll_interval}s)...\n")
        self._heartbeat = time.monotonic()
        self._start_stall_watchdog()
        
        # Initialize live status in DB on first launch
        if get_strategy_by_id(self.strategy_id).get('status') == 'passed':
            start_live_trading(self.strategy_id)
        
        # Resume from last processed bar (loaded from DB by _restore_and_reconcile)
        last_bar_time = getattr(self, 'last_bar_time', None)

        # One-time startup alignment window: consumed on the first SUCCESSFUL
        # signal evaluation after launch (see order_decision for why mid-run
        # alignment would be wrong after a stop-out).
        startup_alignment_pending = True
        # An entry rejected by the broker (e.g. MARKET_HALTED at the daily-close
        # maintenance window) is held here and retried on later polls until it
        # fills, the bar rolls (stale), or price drifts > ENTRY_DRIFT_ATR.
        pending_entry = None
        # The stop-out memory is only checked against the signal series ONCE per
        # launch — after that the loop has seen every bar itself.
        stop_out_gap_checked = False
        if NETTING_ENABLED:
            self.own_units, self.stop_price = _load_own_units(self.strategy_id)
            _sig, _bar = _load_stop_out(self.strategy_id)
            self.stopped_signal = _sig
            try:
                self.stopped_bar = pd.to_datetime(_bar) if _bar else None
            except Exception:
                self.stopped_bar = None
            if self.stopped_signal is not None:
                print(f"[Recovery] {self.strategy_id}: stopped out at {self.stopped_bar} on signal "
                      f"{self.stopped_signal:+d} — no re-entry until the signal changes", flush=True)

        try:
            while True:
                # Liveness stamp for the stall watchdog. Top of the loop, so a
                # hang anywhere in the body (fetch, price, order, DB) is caught.
                self._heartbeat = time.monotonic()
                # Fetch recent candles
                try:
                    candles = self._fetch_candles()
                    if len(candles) == 0:
                        print(f"[{datetime.now().isoformat()}] No candles yet")
                        time.sleep(self.poll_interval)
                        continue
                except Exception as e:
                    print(f"[{datetime.now().isoformat()}] Error fetching candles: {e}")
                    time.sleep(self.poll_interval)
                    continue
                
                # Full timestamp of the most recent completed bar (works for D, H4, H1, etc.)
                current_bar_time = candles['date'].iloc[-1]

                atr = None
                if len(candles) >= 2:
                    tr = pd.concat([
                        candles['high'] - candles['low'],
                        (candles['high'] - candles['close'].shift(1)).abs(),
                        (candles['low'] - candles['close'].shift(1)).abs(),
                    ], axis=1).max(axis=1)
                    atr_window = self.best_params.get('atr_window', 14)
                    atr_series = tr.rolling(atr_window).mean()
                    atr = atr_series.iloc[-1] if not atr_series.empty else None

                # Retry an order the broker rejected at the bar close (market was
                # halted). Runs every poll so it fills as soon as the market
                # reopens. Entries expire on bar roll / drift; exits always retry.
                if pending_entry is not None:
                    price_now = self._get_current_price()
                    action = entry_retry_decision(
                        pending_entry, current_bar_time, price_now, ENTRY_DRIFT_ATR)
                    if action == 'expire':
                        print(f"[{current_bar_time}] Pending {pending_entry['signal']:+d} entry expired (bar rolled)")
                        pending_entry = None
                    elif action == 'skip':
                        drift = abs(price_now - pending_entry['signal_price']) / pending_entry['atr']
                        print(f"[{current_bar_time}] Pending {pending_entry['signal']:+d} entry skipped — "
                              f"price drifted {drift:.2f}×ATR > {ENTRY_DRIFT_ATR}×ATR (not chasing)")
                        pending_entry = None
                    elif action == 'retry':
                        if self._place_order(pending_entry['signal'], price_now, pending_entry['atr']):
                            kind = 'exit' if pending_entry['signal'] == 0 else 'entry'
                            print(f"[{current_bar_time}] Pending {kind} FILLED on retry @ {price_now}")
                            pending_entry = None
                        elif getattr(self, '_last_order_terminal', False):
                            # Drains an order queued before this classification
                            # existed (or one that turned malformed after sizing
                            # changed) instead of retrying it forever.
                            print(f"[{current_bar_time}] Pending {pending_entry['signal']:+d} "
                                  f"ABANDONED — malformed order, retry cannot succeed", flush=True)
                            pending_entry = None
                        # else still halted — keep pending, retry next poll

                # Only act when a new completed bar has arrived
                if last_bar_time != current_bar_time:
                    # Sync with the broker before anything else. A stop-loss can
                    # fire between bars; run_loop otherwise never re-queries the
                    # broker, so self.current_position would stay stale until the
                    # next restart. Both the PnL/circuit-breaker calc and the
                    # signal-flip logic below depend on an accurate position.
                    # In NETTING mode the broker only knows the per-instrument net
                    # (not this sleeve's share), so we trust our persisted own_units
                    # instead of adopting the broker net.
                    if not NETTING_ENABLED:
                        self._reconcile_with_broker()

                    # Pick up portfolio_state.json without a restart. portfolio.py
                    # runs daily at 00:05 and recomputes decay, inverse-vol and
                    # weights; until now those values were frozen at process start,
                    # so an automatic DECAYED verdict (0.5x conviction AND 0.5x
                    # decay_kelly_scale) did nothing until someone restarted the
                    # book. Sizing is computed at ENTRY, so a refresh never resizes
                    # an open position — it changes the NEXT entry.
                    self._refresh_portfolio_state()

                    # Track bar PnL and circuit breaker
                    if len(candles) > 1:
                        bar_return = (candles['close'].iloc[-1] - candles['close'].iloc[-2]) / candles['close'].iloc[-2]
                        position_return = self.current_position * bar_return
                        self.pnl_history.append(position_return)
                        self._update_kelly()

                        breaker_result = self.breaker.feed_return(position_return)
                        action = breaker_result['action']
                        current_dd = breaker_result['current_drawdown']

                        if action == 'halt' and not self.halted:
                            self.halted = True
                            notify_drawdown_alert(self.strategy_id, current_dd, 'halt')
                            print(f"[{current_bar_time}] Drawdown halt triggered: {current_dd:.2%}")
                            if self.current_position != 0:
                                entry_price = float(candles['close'].iloc[-1])
                                self._place_order(0, entry_price, atr)
                        elif action == 'resume' and self.halted:
                            self.halted = False
                            notify_drawdown_alert(self.strategy_id, current_dd, 'resume')
                            print(f"[{current_bar_time}] Drawdown recovered: {current_dd:.2%}")

                        print(f"[{current_bar_time}] [{self.timeframe}] Bar return: {bar_return:+.4f}, Position: {self.current_position:+d}, P&L: {position_return:+.4f}")

                        # Persist this bar. self.current_position is the position held
                        # DURING the bar — the new signal is not generated until below —
                        # so it is the correct multiplier for this bar's return.
                        _own_units, _ = _load_own_units(self.strategy_id)
                        try:
                            _q2usd = self._quote_to_usd_rate()
                        except Exception:
                            _q2usd = 1.0
                        _record_sleeve_bar(
                            self.strategy_id, current_bar_time, self.current_position,
                            bar_return, position_return,
                            float(candles['close'].iloc[-1]), _own_units, _q2usd)

                    last_bar_time = current_bar_time
                    self.last_bar_time = current_bar_time  # keep attribute in sync for _place_order
                    self._update_metrics(force=True)

                    # Generate signal from the newly completed bar
                    signal_ok = False
                    try:
                        # Inject archetype-specific columns (macro rates/yields,
                        # session labels, news, pair spread) — must match what
                        # the validator injected, or the strategy KeyErrors.
                        signal_df = candles
                        if self.archetype and self.archetype != 'standard':
                            try:
                                from supplementary_data import inject_supplementary_data
                                signal_df = inject_supplementary_data(
                                    candles, self.archetype, self.instrument,
                                    self.instrument2, None, None, self.timeframe,
                                )
                            except Exception as inj_e:
                                print(f"  Supplementary-data injection failed "
                                      f"({self.archetype}): {inj_e}")
                                latest_signal = self.prev_signal
                                raise
                        signals = self.strategy_func(signal_df, self.best_params)
                        latest_signal = int(signals.iloc[-1]) if len(signals) > 0 else 0
                        signal_ok = True
                        # Use signal from the PREVIOUS candle as the true prior signal.
                        # This avoids false flips on restart: if the strategy was already
                        # signaling 1 two bars ago and still signals 1 now, no order fires.
                        # prev_signal from DB is only a fallback when candle history is too short.
                        if len(signals) >= 2:
                            self.prev_signal = int(signals.iloc[-2])
                    except Exception as e:
                        print(f"  Error generating signal: {e}")
                        latest_signal = self.prev_signal  # hold last known signal on error

                    # Expire the stop-out memory the moment the strategy says
                    # something OTHER than what it said when the stop fired —
                    # that is the "until the signal changes" half of the rule,
                    # and it is read off the RAW strategy signal, before the
                    # stop below can force it to 0.
                    if signal_ok and self.stopped_signal is not None:
                        if not stop_out_gap_checked:
                            # First evaluation after start: the signal may have
                            # changed and changed back while the process was down.
                            stop_out_gap_checked = True
                            if not stop_out_still_binding(
                                    list(signals), list(candles['date']),
                                    self.stopped_signal, self.stopped_bar):
                                print(f"[{current_bar_time}] Stop-out memory dropped — signal moved "
                                      f"off {self.stopped_signal:+d} while the process was down", flush=True)
                                self.stopped_signal = self.stopped_bar = None
                                _save_stop_out(self.strategy_id, None, None)
                        if self.stopped_signal is not None and latest_signal != self.stopped_signal:
                            print(f"[{current_bar_time}] Stop-out memory cleared: signal "
                                  f"{self.stopped_signal:+d} → {latest_signal:+d}", flush=True)
                            self.stopped_signal = self.stopped_bar = None
                            _save_stop_out(self.strategy_id, None, None)

                    # Netting software stop: a netted position can't carry a
                    # per-sleeve broker stop, so enforce it here. If THIS bar
                    # breached our stop, force flat -> the close path sends our
                    # closing delta (only our share, not the whole net), and the
                    # stop-out is RECORDED so the next restart's 'align' does not
                    # walk straight back into the position it just stopped out of.
                    force_flat = False
                    if NETTING_ENABLED and getattr(self, 'own_units', 0.0) != 0 and getattr(self, 'stop_price', None):
                        bar_low = float(candles['low'].iloc[-1]); bar_high = float(candles['high'].iloc[-1])
                        if (self.own_units > 0 and bar_low <= self.stop_price) or \
                           (self.own_units < 0 and bar_high >= self.stop_price):
                            print(f"[{current_bar_time}] Netting software stop @ {self.stop_price} hit -> flat", flush=True)
                            self.stopped_signal = latest_signal
                            self.stopped_bar = current_bar_time
                            stop_out_gap_checked = True   # this bar IS the stop-out; no gap to check
                            _save_stop_out(self.strategy_id, latest_signal, current_bar_time)
                            latest_signal = 0
                            force_flat = True

                    # Trade on signal flips — plus a ONE-TIME startup alignment
                    # when the strategy is already mid-position at launch (no
                    # flip will occur for up to max_holding bars, so the sleeve
                    # silently diverges from its validation; see order_decision).
                    decision = order_decision(
                        latest_signal, self.prev_signal, self.current_position,
                        self.halted, startup_alignment_pending and signal_ok,
                        self.stopped_signal,
                    )
                    if force_flat and decision is None:
                        # The stop expressed itself by forcing latest_signal to 0,
                        # so a sleeve whose prev_signal was ALREADY 0 (missed flip
                        # while down, an expired pending exit) produced no flip and
                        # therefore no close — leaving a stopped-out position open
                        # with a stop that re-reads as breached on every later bar,
                        # forever. The stop must close regardless of the signal.
                        decision = 'flip'
                    if signal_ok:
                        startup_alignment_pending = False
                        # Publish the signal EVERY evaluated bar, not only when a
                        # decision fires. Publishing only on flip/align left the
                        # column stale for as long as a sleeve held a position
                        # without flipping — and a live_status row created by
                        # update_live_metrics' UPSERT starts at the 0 default, so
                        # a sleeve that never flipped after that read as FLAT
                        # forever. Measured 2026-07-29: eurusd_i9 and xcuusd_i27
                        # (the two whose rows were created outside
                        # start_paper_trading) both showed current_signal=0 while
                        # holding real -1 positions.
                        # This matters because _get_corr_scale halves size when a
                        # correlated peer is positioned the SAME way — a peer
                        # wrongly reading 0 means the conflict is MISSED and the
                        # sleeve sizes at FULL instead of half, i.e. the failure
                        # is risk-INCREASING. Republishing every bar makes a stale
                        # row self-heal within one bar instead of waiting for a
                        # flip that may be weeks away.
                        try:
                            update_live_signal(self.strategy_id, latest_signal)
                        except Exception as e:
                            print(f"  [Portfolio] signal publish failed: {e}", flush=True)
                    if decision is not None:
                        if decision == 'align':
                            print(f"[{current_bar_time}] Startup alignment: strategy signal "
                                  f"{latest_signal:+d} vs broker position {self.current_position:+d} "
                                  f"— opening to match validation")
                        else:
                            print(f"[{current_bar_time}] Signal flip: {self.prev_signal:+d} → {latest_signal:+d}")
                        self.prev_signal = latest_signal
                        # Publish signal to DB so correlated peers can see it
                        try:
                            update_live_signal(self.strategy_id, latest_signal)
                        except Exception:
                            pass
                        if not self.halted and latest_signal != self.current_position:
                            entry_price = float(candles['close'].iloc[-1])
                            filled = self._place_order(latest_signal, entry_price, atr)
                            kind = 'Exit' if latest_signal == 0 else 'Entry'
                            if not filled and getattr(self, '_last_order_terminal', False):
                                # Malformed order — retrying can never succeed, so
                                # do NOT queue it. Queueing also drops the loop to
                                # the 300s cadence, firing a doomed order every
                                # five minutes indefinitely.
                                pending_entry = None
                                print(f"[{current_bar_time}] {kind} {latest_signal:+d} REJECTED as "
                                      f"malformed — not queued for retry (see reason above)",
                                      flush=True)
                            elif not filled:
                                # Broker rejected (likely MARKET_HALTED) — retry on
                                # later polls. Entries expire on bar roll / drift;
                                # exits retry unconditionally until filled.
                                pending_entry = {'signal': latest_signal,
                                                 'signal_price': entry_price,
                                                 'bar_time': current_bar_time,
                                                 'atr': atr}
                                print(f"[{current_bar_time}] {kind} {latest_signal:+d} not filled "
                                      f"(market likely closed) — pending retry")
                            else:
                                pending_entry = None
                            # _place_order already saves state after orders; save here covers no-order flip
                        else:
                            save_live_state(
                                self.strategy_id,
                                self.current_position,
                                self.entry_price,
                                str(current_bar_time),
                                self.prev_signal,
                                self.oanda_trade_id,
                            )
                    else:
                        # No flip but new bar — update last_bar_time in DB
                        save_live_state(
                            self.strategy_id,
                            self.current_position,
                            self.entry_price,
                            str(current_bar_time),
                            self.prev_signal,
                            self.oanda_trade_id,
                        )
                else:
                    self._update_metrics()  # periodic metrics between bars
                
                # Wait for next poll — but retry a pending (maintenance-halted)
                # order fast so it fills near the signal price, not an hour late.
                time.sleep(PENDING_RETRY_INTERVAL if pending_entry is not None
                           else self.poll_interval)
        
        except KeyboardInterrupt:
            print(f"\n\n[{datetime.now().isoformat()}] Keyboard interrupt: stopping live trader")
            # Close any open position
            if self.current_position != 0:
                try:
                    latest_price = self.entry_price if self.entry_price > 0 else 0.0
                    self._place_order(0, latest_price, None)
                except Exception:
                    pass
        
        except Exception as e:
            print(f"\nFatal error in trading loop: {e}")
            print(traceback.format_exc())


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(description='Run live paper trading for validated strategy')
    parser.add_argument('strategy_id', help='Strategy ID to trade')
    parser.add_argument('--instrument', default='EUR_USD', help='Instrument to trade (default: EUR_USD)')
    args = parser.parse_args()
    
    # Check credentials
    if not OANDA_ACCOUNT_ID or not OANDA_API_TOKEN:
        print("ERROR: OANDA_ACCOUNT_ID and OANDA_API_TOKEN env vars required")
        sys.exit(1)
    
    # Initialize database
    init_db()
    
    # Create and run trader
    try:
        trader = LiveTrader(args.strategy_id, args.instrument)
        trader.run_loop()
    
    except Exception as e:
        print(f"\nERROR: {e}")
        print(traceback.format_exc())
        sys.exit(1)


if __name__ == '__main__':
    main()
