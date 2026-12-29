#!/usr/bin/env python3
"""Read-only current-book counterfactual using live-like Oanda risk sizing."""
import argparse
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import ctrader_costs
import portfolio
import kelly_policy
from ctrader_costs import (
    CTRADER_COMMISSION,
    SWAP_DERIVED,
    SWAP_PCT_NOTIONAL_DAY,
    SWAP_PER_UNIT_DAY,
    SWAP_SEVEN_DAY_NO_TRIPLE,
    SWAP_SEVEN_DAY_PLUS_TRIPLE,
    TEE_SWAP_FREE,
    commission as _commission,
    half_spread as _half_spread,
    swap_charge,
)
from data_fetcher import get_candles_date_range
from supplementary_data import inject_supplementary_data
from validator import create_strategy_function

RISK = 0.005
MAX_RISK = 0.02
# Mirrors fix_runner.FIXED_RISK_USD so the sim can price the fixed-dollar sizing
# mode the runner supports. 0 (default) = percent-of-equity, the deployed path.
FIXED_RISK_USD = float(os.getenv('FIXED_RISK_USD') or '0')

# Pre-window history fetched to warm indicators and Kelly/decay state. THE ONE
# TRUE VALUE: the CLI below and scripts/build_sleeve_cache.py both read it from
# here. They disagreed (1825 vs 400) until 2026-10-06 — a cache built at 400d
# shifts ATR/Kelly/decay at the window start and cost risk_model_sim's baseline
# check 808 of end equity, which then read as a harness defect instead of a
# cache one.
DEFAULT_WARMUP_DAYS = 1825
# Kelly comes from kelly_policy, the same object both live books use. This file
# held a THIRD copy of the constants and formula until 2026-07-31; it was
# behaviourally equivalent but recomputed every 21 bars against the books' every
# bar, and — worse — had no ENABLED switch, so disabling the overlay for live
# trading would have left this simulator still modelling 2x and reporting risk
# figures for a book that was no longer being traded.
KELLY_WINDOW = kelly_policy.ACTIVE_WINDOW
KELLY_MIN_TRADES = kelly_policy.MIN_TRADES
KELLY_RECOMPUTE = kelly_policy.RECOMPUTE_EVERY
DECAY_ENTRIES = 30
DECAY_RECHECK_DAYS = 21

# Swap tables (SWAP_PER_UNIT_DAY, SWAP_PCT_NOTIONAL_DAY, SWAP_DERIVED,
# SWAP_SEVEN_DAY_NO_TRIPLE, SWAP_SEVEN_DAY_PLUS_TRIPLE, TEE_SWAP_FREE) and
# CTRADER_COMMISSION live in `ctrader_costs.py` and are re-exported above.

# Weekend-flat scoped to the instruments whose weekend carry is material:
# >= 0.15% of notional per weekend, measured: WTI 4.165%, ETH 0.429%, XAG 0.206%,
# BTC 0.186%. FX is 0.025-0.052% and is held.
#
# NAS100_USD LEFT THIS SET 2026-09-07. It qualified at 0.376% of notional, computed
# when its swap was -35.875/unit/day. The broker cut that rate 9.97x (see the pip-0
# note above), and the weekend charge is LINEAR in the rate, so the same basis now
# gives 0.0377% — a quarter of the 0.15% bar, and the smallest weekend carry of any
# instrument that was ever in this set. Cross-check from scripts/rollflat_screen.py:
# 0.01597%/day over a 3-day Friday roll is 0.048%. Both are far below the bar.
#
# This set is the SIMULATOR's 'selective' scope and it is NOT the live one — the
# runner reads WEEKEND_FLAT_INSTRUMENTS (fix_runner.py, default
# SPX500_USD,XAG_USD,XCU_USD, and WEEKEND_FLAT itself defaults off). The two have
# never matched, so this edit changes no live behaviour; do not read it as one.
SELECTIVE_FLAT = {'WTICO_USD', 'XAG_USD', 'BTC_USD', 'ETH_USD'}

# Cash-index CFDs — the instruments that pay daily financing on full notional and
# whose session boundary IS the 21:00 roll.
INDICES = {'NAS100_USD', 'DE30_EUR', 'SPX500_USD', 'US30_USD', 'JP225_USD',
           'AU200_AUD', 'HK33_HKD', 'UK100_GBP', 'CN50_USD'}


def roll_flat_scope(spec):
    """Parse a --roll-flat scope into a predicate-ready set, or None for 'all'.

    Accepts 'off', 'all', 'indices', or a comma-separated list whose tokens are
    instrument ids and/or the literal 'indices' (which expands to INDICES). So
    'indices,XAU_USD' is the index set plus gold. 'indices' alone is byte-identical
    to the old behaviour, which every prior roll-flat figure was produced under.

    WHY A SET AND NOT A FLAG. Roll-flat pays a full round trip in place of one
    day's carry, and both legs are LINEAR in units — so whether it wins is a
    per-instrument ratio (carry/day ÷ round trip), not a book-wide policy.

    ⚠ THE RATIOS ARE NO LONGER LISTED HERE. Run scripts/rollflat_screen.py — it
    recomputes them from the live swap tables and this module's own cost functions.
    A hand-copied constant in a docstring cannot notice when its inputs change, and
    the list that used to sit here went stale twice within a week of being written:

      * "XCU 1.28x" was computed against the XAG-proxy rate that 2026-08-14 replaced
        with the broker's own card, 10.4x lower. XCU is really 0.17x — it was never
        a candidate, and the number said it was.
      * "BELOW ONE for ... every FX pair" was an artifact of the swap tables, not a
        property of FX. USD_JPY was in NEITHER table, so swap_charge returned 0.0
        and its ratio was zero for the one reason unrelated to economics; it is
        1.89x with the real rate in (2026-08-22). EUR_JPY, GBP_JPY and GBP_USD all
        carried the unsourced -0.000120 placeholder, and GBP_USD was in the wrong
        table besides, overstating its carry ~1.8x.

    Only NAS100 17.94x, DE30 2.79x, XAU 2.43x, SPX500 1.45x, XAG 1.39x, ETH 0.85x
    and BTC 0.66x survived re-measurement unchanged, and those are exactly the ones
    whose swap rates were MEASURED rather than derived or missing.

    ⚠ THE NAS100 NUMBER IN THAT LIST IS STALE (and the list is kept as the
    pre-2026-08 record rather than deleted). 17.94x was computed against the
    -35.875 rate; scripts/rollflat_screen.py now produces 1.79x for NAS100 at the
    corrected -3.577 (0.01597%/day carry over a 0.00893% round trip). That ratio
    is the entire economic case for roll-flat on the largest instrument block in
    the book, so do NOT requote 17.94x — run the screen.

    DECIDED 2026-09-07: NAS100 STAYS in the pod's ROLL_FLAT_INSTRUMENTS at 1.79x.
    The ratio collapsed 10x with the swap rate but is still above 1.0, and over
    2024-01-01..2026-09-07 the sleeve paid $744 of spread and $0 of swap — being
    roll-flatted is exactly why its carry is zero. This is settled; a later reader
    finding 1.79x "thin" is re-deriving a question that was already answered, and
    changing the live scope is a DEPLOY, not a tuning call. (DE30 2.79x is carried on
    the stale pre-cut NAS100 anchor and will move if its own card contradicts it;
    SPX500 1.45x is not at risk — a 2026-09-03 accrual confirms that rate to 0.4%.
    See SWAP_PCT_NOTIONAL_DAY.)

    Above 1.0x roll-flat is CHEAPER. That is not the same as better: it changes the
    return stream and its risk, the re-entry fills at a different price, and the
    first live window had all 8 closes rejected on session timing.
    """
    if spec in (None, "off"):
        return set()
    if spec == "all":
        return None                      # None means "every instrument"
    out = set()
    for tok in str(spec).split(","):
        tok = tok.strip()
        if not tok:
            continue
        if tok == "indices":
            out |= INDICES
        else:
            out.add(tok)
    return out


def weekend_flat_scope(spec):
    """Same grammar as roll_flat_scope, with 'selective' expanding to SELECTIVE_FLAT.

    'off' | 'all' | 'selective' | comma-separated instruments (and/or the literal
    'selective'). 'selective' alone reproduces the old behaviour exactly.

    NOTE THE COST HERE IS NOT THE ROUND TRIP. Weekend-flat surrenders the position
    until the signal genuinely CHANGES — order_decision only fires on a change, so
    there is no Monday re-entry. Its economics are therefore dominated by FOREGONE
    EDGE, not by the spread, and it cannot be screened with a carry/round-trip
    ratio the way roll-flat can. It has to be simulated.
    """
    if spec in (None, "off"):
        return set()
    if spec == "all":
        return None
    out = set()
    for tok in str(spec).split(","):
        tok = tok.strip()
        if not tok:
            continue
        if tok == "selective":
            out |= SELECTIVE_FLAT
        else:
            out.add(tok)
    return out


def _weekend_flat_applies(spec, instrument):
    scope = spec if isinstance(spec, (set, frozenset)) or spec is None \
        else weekend_flat_scope(spec)
    return scope is None or instrument in scope


def _roll_flat_applies(spec, instrument):
    scope = spec if isinstance(spec, (set, frozenset)) or spec is None \
        else roll_flat_scope(spec)
    return scope is None or instrument in scope


# Production carry policy (ds81 /srv/ctrader/env, 2026-12-29). Env wins so a
# later scope change reaches backtests without a code edit. AU200_AUD is short-
# biased (0.61x daily headroom vs 1.82x weekend), so it sits on weekend-flat only.
# LTC_USD carries -$0.76/LTC/day symmetric (~1.92%/d at $39.68 vs 0.38% RT = 5.1x).
LIVE_ROLL_FLAT_DEFAULT = ("NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,"
                          "SPX500_USD,WTICO_USD,LTC_USD")
LIVE_WEEKEND_FLAT_DEFAULT = ("NAS100_USD,DE30_EUR,XAU_USD,XAG_USD,AU200_AUD,"
                             "SPX500_USD,WTICO_USD")

def live_carry_scopes():
    """(roll_flat, weekend_flat) specs the prop account actually runs."""
    roll = os.getenv("ROLL_FLAT_INSTRUMENTS") or LIVE_ROLL_FLAT_DEFAULT
    if os.getenv("ROLL_FLAT", "1").lower() in ("0", "false", "off"):
        roll = "off"
    weekend = os.getenv("WEEKEND_FLAT_INSTRUMENTS") or LIVE_WEEKEND_FLAT_DEFAULT
    if os.getenv("WEEKEND_FLAT", "1").lower() in ("0", "false", "off"):
        weekend = "off"
    return roll, weekend

def historical_swap_pct_override():
    """Crypto carry as fraction of notional for multi-year historical replay.

    The per-unit BTC -60 / ETH -4 / LTC -0.76 USD/unit/day cards were sampled
    at 2026 prices; applied to historical prices they distort notional carry.
    pipeline_utils has the fraction-of-notional rates.
    """
    import pipeline_utils as pu
    return {inst: pu.get_daily_swap(inst) for inst in ("BTC_USD", "ETH_USD", "LTC_USD")}

# _half_spread, _commission, and swap_charge live in `ctrader_costs.py`
# and are imported at the top of this module.


def atr(data, window):
    tr = pd.concat([
        data.high - data.low,
        (data.high - data.close.shift(1)).abs(),
        (data.low - data.close.shift(1)).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(window).mean()


def kelly_multiplier(active_returns):
    """Delegates to kelly_policy so this simulator, fix_runner and live_test cannot
    report different sizing for the same book.

    NOTE the input is deliberately NOT the books' reconstruction. `active_returns`
    holds the REALISED in-position return per bar, computed to the exit price when
    a stop triggers, so a stopped bar contributes the stop loss rather than the
    full close-to-close move. That is the more faithful series and is kept — the
    duplication being removed here is the FORMULA, not the input."""
    return kelly_policy.kelly_multiplier(active_returns)


_INSTRUMENT_SIZING = {
    "BTC_USD": (0.001, 1.0, 3), "ETH_USD": (0.001, 10.0, 3),
    "LTC_USD": (0.1, 100.0, 1), "WTICO_USD": (1.0, 5000.0, 0),
}
_DEFAULT_SIZING = (1.0, 50000.0, 0)

# VENUE MATTERS, AND IT IS NOT A DETAIL. The table above is OANDA's, which is
# correct for the paper book — but the PROP book executes on cTrader, whose
# minimums differ by up to three orders of magnitude in BOTH directions:
# indices are 0.01 there against 1.0 here (100x FINER), while every FX pair is
# 1000 against 1.0 (1000x COARSER). Because _clamp_units FLOORS UP to the
# minimum, scoring the prop book with the OANDA table fabricates index positions
# ~100x too large. Measured 2026-08-04 at $100k, RISK 0.005: OANDA specs report
# worst day -2.39% / maxDD -5.49%, cTrader specs -1.51% / -3.86%, i.e. the
# sanctioned montecarlo path was reporting the live prop book as roughly twice
# as risky (and twice as profitable) as it is. At $10k the error was far worse.
# So: any PROP risk number must be run with --venue ctrader.
_CT_SPEC = None


def _ct_spec():
    """{instrument: (min_units, step_units)} from the venue's own symbol dump.

    Wire volume is centi-units, exactly as fix_runner._CT_VOL_SPEC reads it.
    Loaded lazily so the OANDA path never needs the file to exist."""
    global _CT_SPEC
    if _CT_SPEC is None:
        path = Path(__file__).with_name("ctrader_symbols.json")
        raw = json.loads(path.read_text())
        _CT_SPEC = {k: (v["min_volume"] / 100.0, v["step_volume"] / 100.0)
                    for sec in ("instruments", "unmapped_but_available")
                    for k, v in raw.get(sec, {}).items()}
    return _CT_SPEC


def _sizing(instrument):
    return _INSTRUMENT_SIZING.get(instrument, _DEFAULT_SIZING)


def _clamp_units(units, instrument, venue="oanda"):
    if venue == "ctrader":
        spec = _ct_spec()
        if instrument not in spec:
            return 0.0            # not offered on cTrader -> the sleeve cannot trade
        minimum, step = spec[instrument]
        # Mirrors fix_runner.round_vol exactly: round to the step, then floor to
        # the minimum. Deliberately NOT the OANDA precision-truncation above.
        return max(round(float(units) / step) * step, minimum)
    minimum, maximum, precision = _sizing(instrument)
    units = min(max(float(units), minimum), maximum)
    scale = 10 ** precision
    return np.floor(units * scale) / scale


def min_lot_implied_risk(instrument, stop_mult, atr_value, equity, quote_to_usd=1.0):
    """Risk fraction implied by ONE minimum lot — the quantity fix_runner gates on."""
    spec = _ct_spec()
    if instrument not in spec:
        return float("inf")
    minimum = spec[instrument][0]
    return minimum * stop_mult * atr_value * quote_to_usd / max(equity, 1e-9)


def risk_units(equity, atr_value, stop_mult, weight_scale, corr_scale, kelly, decay,
               risk=RISK, max_risk=MAX_RISK, quote_to_usd=1.0, instrument=None,
               venue="oanda", skip_min_lot=False):
    if not np.isfinite(atr_value) or atr_value <= 0 or quote_to_usd <= 0:
        return 0.0
    if FIXED_RISK_USD > 0:
        dollars = min(FIXED_RISK_USD * weight_scale * corr_scale * kelly * decay,
                      equity * max_risk)
    else:
        dollars = equity * min(risk * weight_scale * corr_scale * kelly * decay, max_risk)
    if not np.isfinite(dollars) or dollars <= 0:
        return 0.0
    units = dollars / (stop_mult * atr_value * quote_to_usd)
    if instrument is None:
        return units
    # THE TWO BOOKS BEHAVE DIFFERENTLY AT THE FLOOR and it is easy to model the
    # wrong one. live_test FLOORS to the minimum (np.clip) and therefore always
    # trades; fix_runner REFUSES the open when the minimum lot alone implies more
    # than MAXRISK. Modelling the prop book with floor semantics silently trades
    # sleeves the live runner declines every single pass.
    if skip_min_lot and venue == "ctrader":
        if min_lot_implied_risk(instrument, stop_mult, atr_value, equity, quote_to_usd) > max_risk:
            return 0.0
    return _clamp_units(units, instrument, venue)


def _quote_to_usd_pair(instrument):
    quote = instrument.split("_", 1)[-1] if "_" in instrument else "USD"
    if quote == "USD":
        return None, False
    direct = {"EUR": "EUR_USD", "GBP": "GBP_USD", "AUD": "AUD_USD", "NZD": "NZD_USD"}
    inverse = {"JPY": "USD_JPY", "CHF": "USD_CHF", "CAD": "USD_CAD", "HKD": "USD_HKD", "SGD": "USD_SGD"}
    if quote in direct:
        return direct[quote], False
    if quote in inverse:
        return inverse[quote], True
    return None, False


def _add_quote_to_usd(data, instrument, start, end, granularity):
    pair, inverse = _quote_to_usd_pair(instrument)
    if not pair:
        data["quote_to_usd"] = 1.0
        return data
    fx = get_candles_date_range(pair, start, end, granularity=granularity)[["date", "close"]].copy()
    fx["date"] = pd.to_datetime(fx["date"])
    fx["quote_to_usd"] = 1.0 / fx["close"] if inverse else fx["close"]
    return data.merge(fx[["date", "quote_to_usd"]], on="date", how="left").assign(
        quote_to_usd=lambda x: x.quote_to_usd.ffill().bfill())


def decay_multiplier(closed_returns, current, last_check, current_scale):
    if last_check is not None and current < last_check + pd.Timedelta(days=DECAY_RECHECK_DAYS):
        return current_scale, last_check
    if len(closed_returns) < DECAY_ENTRIES:
        return 1.0, current
    recent = closed_returns[-DECAY_ENTRIES:]
    return (0.5 if np.mean(recent) <= 0 else 1.0), current


@dataclass
class Sleeve:
    sid: str
    instrument: str
    frame: pd.DataFrame
    signal: pd.Series
    atr: pd.Series
    weight_scale: float
    peers: set
    stop_mult: float
    quote_to_usd: pd.Series = None
    units: float = 0.0
    direction: int = 0
    prev_target: object = None
    entry: float = 0.0
    stop: float = 0.0
    active_returns: list = field(default_factory=list)
    closed_returns: list = field(default_factory=list)
    kelly: float = 0.5
    decay: float = 1.0
    # The multiplier fix_runner actually applies, baked into portfolio_state.json by
    # portfolio.py's decay scan. Distinct from `decay` above, which this simulator
    # derives from its OWN closed trades (mean of the last 30) — a different rule
    # that disagrees with the shipped vector in both directions. Only used under
    # respect_state_decay; 1.0 for a state file that carries no decay block.
    state_decay: float = 1.0
    last_decay_check: object = None
    pnl: float = 0.0
    # sleeve.pnl accumulates over the WARMUP too (only `equity` is gated by
    # in_evaluation), so it is not comparable with swap_paid/spread_paid, which
    # are. pnl_eval is the in-window figure — the one to use for attribution.
    pnl_eval: float = 0.0
    swap_paid: float = 0.0
    spread_paid: float = 0.0
    comm_paid: float = 0.0
    bars_held: int = 0
    bars_seen: int = 0
    entries: int = 0
    kelly_checks: int = 0
    decay_events: int = 0
    # Last observed close / quote rate, carried so book exposure can be marked on
    # a bar this sleeve did not trade (instruments do not share a calendar).
    mark: float = 0.0
    markq: float = 1.0
    # Cumulative unrealized P&L of the currently open position (in evaluation),
    # tracked so realized_balance + sum(s.unrealized) == equity exactly.
    unrealized: float = 0.0


def _state(path):
    raw = json.loads(Path(path).read_text())
    weights = raw.get("weights", {})
    n = raw.get("n_strategies", len(weights))
    peers = {}
    for pair in raw.get("correlated_pairs", []):
        peers.setdefault(pair["a"], set()).add(pair["b"])
        peers.setdefault(pair["b"], set()).add(pair["a"])
    state_decay = raw.get("decay_kelly_scale") or {}
    return weights, n, peers, state_decay


def _drop_stale_flat_bars(df):
    """Drop repeated zero-range candles equal to the prior close.

    OANDA's practice feed returned multi-week blocks of BTC_USD 20095.0 and
    ETH_USD 1425.62 (Mar-Apr 2023) where open=high=low=close repeated every day.
    Those bars collapse ATR to ~0, which makes risk_units size an enormous
    position right before the first real candle jumps back to market — the
    +254% single-day book jump on 2023-04-04 came from exactly this. A bar that
    is exactly the previous close on all four prices carries no price discovery;
    drop it before indicators and ATR are computed."""
    if df.empty or not {'open', 'high', 'low', 'close'} <= set(df.columns):
        return df
    pc = df['close'].shift(1)
    stale = ((df['open'] == pc) & (df['high'] == pc)
             & (df['low'] == pc) & (df['close'] == pc))
    return df.loc[~stale].reset_index(drop=True)


def load_sleeves(start, end, warmup_days, state_path, allow_partial=False,
                 min_coverage_days=180):
    weights, n, peer_map, state_decay = _state(state_path)
    rows = {r["id"]: r for r in portfolio.load_strategies()}
    missing = set(weights) - set(rows)
    if missing and not allow_partial:
        raise RuntimeError(f"state sleeves missing from paper_trading DB: {sorted(missing)}")
    fetch_start = (pd.Timestamp(start) - pd.Timedelta(days=warmup_days)).strftime("%Y-%m-%d")
    latest_closed_day = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    fetch_end = min(end, latest_closed_day)
    sleeves = []
    coverage = []
    for sid, weight in weights.items():
        row = rows.get(sid)
        if row is None:
            continue
        try:
            inst = row.get("instrument") or portfolio._infer_instrument(sid)
            tf = row.get("timeframe") or "D"
            data = get_candles_date_range(inst, fetch_start, fetch_end, granularity=tf).reset_index(drop=True)
            data = _drop_stale_flat_bars(data)
            data["date"] = pd.to_datetime(data["date"])
            # COVERAGE GUARD. A sleeve whose instrument has no bars before `start`
            # cannot warm up its indicators: it trades from its first bar with NaN/0
            # lookbacks and a mis-scaled ATR. That is not a bad strategy, it is a bad
            # WINDOW, and it produced the 2016-03/04 collapse (BTC_USD starts
            # 2016-01-01, ETH_USD starts 2020-01-02) that read as -82% over 10 years.
            # Recorded here so the caller can warn or refuse instead of quoting it.
            _first = data["date"].iloc[0] if len(data) else None
            _cov = int((pd.Timestamp(start) - _first).days) if _first is not None else 0
            coverage.append((sid, inst, _first, _cov))
            archetype = portfolio._infer_archetype(row["code"], row.get("archetype") or "standard",
                                                   instrument2=row.get("instrument2"))
            if archetype != "standard":
                data = inject_supplementary_data(data, archetype, inst, row.get("instrument2"), fetch_start, fetch_end, tf)
            data = _add_quote_to_usd(data, inst, fetch_start, fetch_end, tf)
            params = json.loads(row.get("best_params") or "{}")
            signal = pd.Series(np.asarray(create_strategy_function(row["code"])(data, params)), index=data.index).fillna(0).astype(int)
            if len(signal) != len(data):
                raise ValueError("signal length mismatch")
            sleeves.append(Sleeve(
                sid=sid, instrument=inst, frame=data, signal=signal,
                atr=atr(data, params.get("atr_window", 14)),
                weight_scale=min(float(weight) * n, 3.0), peers=peer_map.get(sid, set()),
                stop_mult=float(params.get("stop_mult", 2.0)),
                quote_to_usd=data["quote_to_usd"],
                state_decay=float(state_decay.get(sid, 1.0))))
        except Exception as exc:
            if not allow_partial:
                raise RuntimeError(f"{sid} reconstruction failed: {exc}") from exc
            print(f"SKIP {sid}: {exc}")
    if not sleeves:
        raise RuntimeError("no sleeves reconstructed")

    # WARN on partial warmup, FAIL on no warmup. The threshold is calendar days of
    # history BEFORE the sim start, because that is what the indicator window needs;
    # the fetch warmup (`warmup_days`) is an upper bound, not a requirement — an
    # instrument that simply did not exist earlier can still be tradeable once it has
    # enough bars of its own.
    short = [(sid, inst, fd, cov) for sid, inst, fd, cov in coverage
             if fd is not None and cov < warmup_days]
    dead = [(sid, inst, fd, cov) for sid, inst, fd, cov in coverage
            if fd is None or cov < min_coverage_days]
    if short:
        print("\n" + "!" * 72)
        print("COVERAGE WARNING — sleeve has less pre-start history than the warmup")
        print("  sim start %s, warmup %d days -> wanted data from %s"
              % (start, warmup_days, fetch_start))
        for sid, inst, fd, cov in sorted(short, key=lambda x: x[3]):
            print("  %-44s %-12s first bar %s  coverage %+d days"
                  % (sid[:44], inst, str(fd)[:10], cov))
        print("  A sleeve in this list trades its early bars with UNWARMED indicators.")
        print("  Shorten the window to the latest first-bar above, or accept it knowingly.")
        print("!" * 72 + "\n")
    if dead and not allow_partial:
        raise RuntimeError(
            "insufficient coverage (< %d days before start) for: %s — this window cannot\n"
            "warm these sleeves. Move --start to after their first bar, drop them, or pass\n"
            "--allow-partial / --min-coverage-days to proceed knowingly."
            % (min_coverage_days,
               ", ".join("%s(%s, %s, %+dd)" % (s_[:40], i, str(f)[:10], c)
                         for s_, i, f, c in sorted(dead, key=lambda x: x[3]))))
    return sleeves


def simulate(sleeves, start, end, initial_equity=100000, risk=RISK, max_risk=MAX_RISK,
             venue="oanda", skip_min_lot=False, charge_swap=False, weekend_flat="off",
             neutralise_decay=False, monday_reentry=False, charge_spread=False,
             tee_swap_free=False, roll_flat="off", respect_state_decay=False,
             swap_pct_override=None):
    ts_start = pd.Timestamp(start)
    ts_end = pd.Timestamp(end)

    # Pre-index each sleeve's dates and extract contiguous numpy arrays once
    # before the bar loop (avoids O(T*S*T) set(frame.date) rebuilds, boolean
    # date scans, and .iloc row extraction on every bar).
    sleeve_order = sorted(sleeves, key=lambda s: s.sid)
    bar_map = {}
    s_meta = {}
    for s in sleeve_order:
        dates_list = s.frame["date"].tolist()
        n_bars = len(dates_list)
        seen_ts = set()
        for pos, d in enumerate(dates_list):
            if d in seen_ts:
                continue
            seen_ts.add(d)
            if d <= ts_end:
                bar_map.setdefault(d, []).append((s, pos))
        s_meta[id(s)] = (
            dates_list,
            n_bars,
            s.frame["open"].to_numpy(dtype=float, copy=False),
            s.frame["high"].to_numpy(dtype=float, copy=False),
            s.frame["low"].to_numpy(dtype=float, copy=False),
            s.frame["close"].to_numpy(dtype=float, copy=False),
            s.signal.to_numpy(copy=False),
            s.atr.to_numpy(dtype=float, copy=False),
            s.quote_to_usd.to_numpy(dtype=float, copy=False) if s.quote_to_usd is not None else None,
            weekend_flat != "off" and _weekend_flat_applies(weekend_flat, s.instrument),
            roll_flat != "off" and charge_swap and _roll_flat_applies(roll_flat, s.instrument),
        )

    timestamps = sorted(bar_map)
    equity = float(initial_equity)
    realized_balance = float(initial_equity)
    daily = []
    for ts in timestamps:
        in_evaluation = ts >= ts_start
        bar_entries = bar_map[ts]
        pre_equity = equity
        pre_balance = realized_balance
        day_base = max(pre_balance, pre_equity)
        pnl = 0.0
        realized_delta = 0.0
        directions = {s.sid: s.direction for s in sleeves}
        is_thursday = ts.weekday() == 3
        for sleeve, i in bar_entries:
            if i == 0:
                continue
            (dates_list, n_bars, open_arr, high_arr, low_arr, close_arr,
             sig_arr, atr_arr, q2u_arr, wf_ok, rf_ok) = s_meta[id(sleeve)]
            row_open = float(open_arr[i])
            row_high = float(high_arr[i])
            row_low = float(low_arr[i])
            row_close = float(close_arr[i])
            prev_close = float(close_arr[i - 1])
            q2u_open = float(q2u_arr[i - 1]) if q2u_arr is not None else 1.0
            q2u_close = float(q2u_arr[i]) if q2u_arr is not None else 1.0
            sleeve.mark = row_close
            sleeve.markq = q2u_close

            if i % KELLY_RECOMPUTE == 0:
                sleeve.kelly = kelly_multiplier(sleeve.active_returns)
                sleeve.kelly_checks += 1
            if respect_state_decay:
                # THE DEPLOYED RULE: fix_runner multiplies a flat multiplier read
                # from portfolio_state.json, refreshed only when a state is shipped.
                # It does not move intra-run, which is the whole difference from
                # decay_multiplier below.
                sleeve.decay = sleeve.state_decay
            elif neutralise_decay:
                # decay_multiplier reads this simulator's OWN closed_returns, so a
                # policy that changes which trades close feeds back into its own
                # sizing — a loop that does NOT exist live, where decay reaches the
                # pod as a value baked into portfolio_state.json by portfolio.py's
                # OANDA reconstruction. Any overlay comparison must pin it or it
                # scores the feedback rather than the overlay.
                sleeve.decay = 1.0
            else:
                sleeve.decay, sleeve.last_decay_check = decay_multiplier(
                    sleeve.closed_returns, ts, sleeve.last_decay_check, sleeve.decay)

            # Execute signal flips from bar i-1 close at bar i OPEN, BEFORE
            # simulating bar i's intrabar stop check and close mark. That way
            # new entries earn/risk bar i (and can stop out on bar i), and exits
            # do not linger one extra bar past the signal change.
            bar_ref = prev_close
            target = int(sig_arr[i - 1])
            flipped = sleeve.prev_target is None or target != sleeve.prev_target
            sleeve.prev_target = target
            if flipped and target != sleeve.direction:
                if sleeve.direction:
                    gap_move = sleeve.direction * (row_open - prev_close) * sleeve.units * q2u_open
                    pnl += gap_move
                    sleeve.pnl += gap_move
                    c_exit = 0.0
                    if in_evaluation:
                        sleeve.pnl_eval += gap_move
                    sleeve.closed_returns.append(
                        sleeve.direction * (row_open - sleeve.entry) / sleeve.entry)
                    if charge_spread:
                        sp = -_half_spread(sleeve.instrument, sleeve.units,
                                           row_open, q2u_open)
                        cm = -_commission(sleeve.instrument, sleeve.units,
                                          row_open, q2u_open, venue, 1)
                        c_exit = sp + cm
                        pnl += c_exit; sleeve.pnl += c_exit
                        if in_evaluation:
                            sleeve.spread_paid += sp; sleeve.comm_paid += cm
                            sleeve.pnl_eval += c_exit
                    if in_evaluation:
                        realized_delta += sleeve.unrealized + gap_move + c_exit
                    sleeve.unrealized = 0.0
                sleeve.units = sleeve.direction = 0
                if target:
                    corr = 0.5 if any(directions.get(peer) == target for peer in sleeve.peers) else 1.0
                    atr_prev = float(atr_arr[i - 1])
                    units = risk_units(pre_equity, atr_prev, sleeve.stop_mult,
                                       sleeve.weight_scale, corr, sleeve.kelly, sleeve.decay, risk, max_risk,
                                       q2u_open, sleeve.instrument,
                                       venue, skip_min_lot)
                    if units:
                        sleeve.direction, sleeve.units, sleeve.entry = target, units, row_open
                        sleeve.stop = sleeve.entry - target * sleeve.stop_mult * atr_prev
                        sleeve.unrealized = 0.0
                        sleeve.entries += 1
                        bar_ref = row_open
                        if charge_spread:
                            sp = -_half_spread(sleeve.instrument, sleeve.units,
                                               float(sleeve.entry), q2u_open)
                            cm = -_commission(sleeve.instrument, sleeve.units,
                                              float(sleeve.entry), q2u_open,
                                              venue, 1)
                            c = sp + cm
                            pnl += c; sleeve.pnl += c
                            if in_evaluation:
                                sleeve.spread_paid += sp; sleeve.comm_paid += cm
                                sleeve.pnl_eval += c
                                realized_delta += c
                        if sleeve.decay == 0.5:
                            sleeve.decay_events += 1

            if sleeve.direction:
                stopped = False
                exit_price = row_close
                if sleeve.direction > 0 and row_low <= sleeve.stop:
                    # Gap-through-stop fills at row.open, not the unachievable stop price.
                    exit_price = min(row_open, float(sleeve.stop))
                    stopped = True
                elif sleeve.direction < 0 and row_high >= sleeve.stop:
                    exit_price = max(row_open, float(sleeve.stop))
                    stopped = True
                move = sleeve.direction * (exit_price - bar_ref) * sleeve.units * q2u_close
                pnl += move
                sleeve.pnl += move
                if in_evaluation:
                    sleeve.pnl_eval += move
                active_return = sleeve.direction * (exit_price - bar_ref) / bar_ref
                sleeve.active_returns.append(active_return)
                if stopped:
                    c_stop = 0.0
                    sleeve.closed_returns.append(
                        sleeve.direction * (exit_price - sleeve.entry) / sleeve.entry)
                    if charge_spread:
                        sp = -_half_spread(sleeve.instrument, sleeve.units,
                                           exit_price, q2u_close)
                        cm = -_commission(sleeve.instrument, sleeve.units,
                                          exit_price, q2u_close, venue, 1)
                        c_stop = sp + cm
                        pnl += c_stop; sleeve.pnl += c_stop
                        if in_evaluation:
                            sleeve.spread_paid += sp; sleeve.comm_paid += cm
                            sleeve.pnl_eval += c_stop
                    if in_evaluation:
                        realized_delta += sleeve.unrealized + move + c_stop
                    sleeve.unrealized = 0.0
                    sleeve.units = sleeve.direction = 0
                elif in_evaluation:
                    sleeve.unrealized += move

            if in_evaluation:
                sleeve.bars_seen += 1
                sleeve.bars_held += 1 if sleeve.direction else 0

            # Calendar gap to THIS sleeve's next bar. Instruments do not share a
            # calendar, so it has to be per-sleeve rather than book-level.
            gap_days = int((dates_list[i + 1] - ts).days) if i + 1 < n_bars else 0

            # WEEKEND FLAT. OANDA daily bars are stamped with the bar's START and
            # there is no Friday- or Saturday-stamped bar (verified: the daily
            # index runs Sunday..Thursday), so the THURSDAY-stamped bar IS the
            # Friday session and its close is the Friday close — the last moment
            # before the 21:00 rollover.
            #
            # WITHOUT --monday-reentry THE POSITION IS NOT RE-OPENED. prev_target
            # is left untouched, so the Sunday bar sees target == prev_target,
            # `flipped` is False, and no entry is taken. That models
            # WEEKEND_FLAT_REENTRY=0. Since 2026-08-17 the runner's DEFAULT is the
            # other arm — fix_runner.weekend_flat_reopen clears the sleeve to
            # FLAT(0) on the first pass of the new broker week — so --monday-reentry
            # is what matches the deployed book, and this branch is the rollback.
            if wf_ok and sleeve.direction and is_thursday:
                sleeve.closed_returns.append(
                    sleeve.direction * (row_close - sleeve.entry) / sleeve.entry)
                c_wf = 0.0
                if charge_spread:
                    sp = -_half_spread(sleeve.instrument, sleeve.units,
                                       row_close, sleeve.markq)
                    cm = -_commission(sleeve.instrument, sleeve.units,
                                      row_close, sleeve.markq, venue, 1)
                    c_wf = sp + cm
                    pnl += c_wf; sleeve.pnl += c_wf
                    if in_evaluation:
                        sleeve.spread_paid += sp; sleeve.comm_paid += cm
                        sleeve.pnl_eval += c_wf
                if in_evaluation:
                    realized_delta += sleeve.unrealized + c_wf
                sleeve.unrealized = 0.0
                sleeve.units = sleeve.direction = 0
                if monday_reentry:
                    sleeve.prev_target = 0

            # ROLL-FLAT: close before the 21:00 roll and reopen after, so the
            # position is never ON the books at the rollover instant and no swap
            # is charged. Closing and reopening across midnight also realizes
            # floating P&L into balance on the live venue.
            if rf_ok and sleeve.direction and sleeve.units:
                sp = -(2.0 * _half_spread(sleeve.instrument, sleeve.units,
                                          row_close, sleeve.markq))
                cm = -_commission(sleeve.instrument, sleeve.units,
                                  row_close, sleeve.markq, venue, 2)
                c = sp + cm
                pnl += c; sleeve.pnl += c
                if in_evaluation:
                    sleeve.spread_paid += sp; sleeve.comm_paid += cm
                    sleeve.pnl_eval += c
                    realized_delta += sleeve.unrealized + c
                    sleeve.unrealized = 0.0
            # SWAP on whatever is still open, carried into the next bar.
            elif charge_swap and sleeve.direction and sleeve.units:
                cost = swap_charge(sleeve.instrument, sleeve.units, row_close,
                                   sleeve.markq, gap_days, gap_days >= 3,
                                   tee_swap_free, swap_pct_override=swap_pct_override)
                pnl += cost
                sleeve.pnl += cost
                if in_evaluation:
                    sleeve.pnl_eval += cost
                    realized_delta += cost
                    sleeve.swap_paid += cost
        if in_evaluation:
            equity += pnl
            realized_balance += realized_delta
            r_init = r_stop = 0.0
            for s in sleeves:
                if not s.direction or not s.units or not s.stop:
                    continue
                r_init += s.units * abs(s.entry - s.stop) * s.markq
                r_stop += max(0.0, s.direction * (s.mark - s.stop)) * s.units * s.markq
            daily.append((ts, equity, pnl, r_init / equity, r_stop / equity,
                          realized_balance, day_base))
    result = pd.DataFrame(
        daily, columns=["date", "equity", "pnl", "open_risk_initial",
                        "open_risk_to_stop", "realized_balance", "day_base"]
    ).set_index("date")
    return result


def report(result, sleeves, initial_equity, venue="oanda", skip_min_lot=False,
           charge_swap=False, weekend_flat="off", neutralise_decay=False,
           monday_reentry=False, charge_spread=False, tee_swap_free=False,
           roll_flat="off"):
    returns = result.pnl / result.equity.shift(1).fillna(initial_equity)
    vol = returns.std() * np.sqrt(252)
    sharpe = returns.mean() * 252 / vol if vol else np.nan
    dd = result.equity / result.equity.cummax() - 1
    print(f"Start equity: ${initial_equity:,.0f}")
    print(f"End equity:   ${result.equity.iloc[-1]:,.0f}")
    print(f"Return:       {(result.equity.iloc[-1] / initial_equity - 1)*100:+.2f}%")
    print(f"Sharpe:       {sharpe:.3f}")
    print(f"Max drawdown: {dd.min()*100:.2f}%")
    print(f"Worst day:    {returns.min()*100:.2f}%")
    print(f"Sleeves:      {len(sleeves)}")
    print(f"Entries:      {sum(s.entries for s in sleeves)}")
    seen = sum(s.bars_seen for s in sleeves)
    print(f"In market:    {sum(s.bars_held for s in sleeves) / seen * 100:.1f}% of "
          f"sleeve-bars" if seen else "In market:    n/a")
    if charge_swap:
        paid = sum(s.swap_paid for s in sleeves)
        print(f"Swap charged: ${paid:,.0f} ({paid / initial_equity * 100:+.2f}% of "
              f"start equity) — MEASURED rates, both sides pay")
        uncosted = sorted({s.instrument for s in sleeves
                           if not ctrader_costs.is_swap_costed(s.instrument)})
        proxied = sorted({s.instrument for s in sleeves
                          if s.instrument in SWAP_PCT_NOTIONAL_DAY})
        per_inst = {}
        for s in sleeves:
            per_inst[s.instrument] = per_inst.get(s.instrument, 0.0) + s.swap_paid
        for inst, amt in sorted(per_inst.items(), key=lambda kv: kv[1]):
            if amt:
                print(f"    {inst:<12} ${amt:>12,.0f}")
        if proxied:
            print(f"  proxied (no accrual measured): {', '.join(proxied)}")
        if uncosted:
            print(f"  UNCOSTED (charged 0): {', '.join(uncosted)}")
    else:
        print("Swap:         NOT CHARGED — this return is GROSS of rollover")
    if charge_spread:
        sp = sum(s.spread_paid for s in sleeves)
        cm = sum(s.comm_paid for s in sleeves)
        print(f"Spread:       ${sp:,.0f} ({sp / initial_equity * 100:+.2f}%)")
        print(f"Commission:   ${cm:,.0f} ({cm / initial_equity * 100:+.2f}%) — "
              f"{venue} card, charged PER SIDE")
        per_comm = {}
        for s in sleeves:
            per_comm[s.instrument] = per_comm.get(s.instrument, 0.0) + s.comm_paid
        for inst, amt in sorted(per_comm.items(), key=lambda kv: kv[1]):
            if amt:
                print(f"    {inst:<12} ${amt:>12,.0f}")
        if venue == "ctrader":
            spec, held = _ct_spec(), {s.instrument for s in sleeves}
            gone = sorted(i for i in held if i not in spec)
            absent = sorted(i for i in held
                            if i in spec and not ctrader_costs.is_commission_costed(i))
            if gone:
                print(f"  NOT OFFERED on cTrader — 0 entries, weight allocated "
                      f"but dead: {', '.join(gone)}")
            if absent:
                print(f"  UNCOSTED (traded, but NOT on the broker card): "
                      f"{', '.join(absent)}")
    else:
        print("Spread:       NOT CHARGED — entries and exits are free here")
    print(f"Weekend flat: {weekend_flat}"
          + ("" if weekend_flat == "off"
             else (" — flat at the Friday close, "
                   + ("RE-OPENED at the Sunday reopen (COUNTERFACTUAL: needs a "
                      "re-entry state order_decision does not have)"
                      if monday_reentry else
                      "NO Monday re-entry (waits for a real signal flip)"))))
    print(f"Roll flat:    {roll_flat}"
          + ("" if roll_flat == "off" or not charge_swap
             else " — closed and reopened at the bar edge, a round trip charged "
                  "in place of the day's carry")
          + ("" if roll_flat == "off" or charge_swap
             else " — INERT: roll-flat needs --charge-swap"))
    if tee_swap_free:
        print("Swap-free .t: COUNTERFACTUAL — orders on .t symbols are REJECTED")
    if neutralise_decay:
        print("Decay:        PINNED at 1.0 (overlay comparison)")
    # kelly_checks counts CALLS, not effect — the multiplier still runs (and returns
    # 1.0) when the overlay is off, so a bare count reads as "Kelly is active" on a
    # run where no position was levered. State first, count second.
    if kelly_policy.ENABLED:
        print(f"Kelly: {kelly_policy.UP}x/{kelly_policy.FLOOR}x every "
              f"{kelly_policy.RECOMPUTE_EVERY} bar(s) — "
              f"{sum(s.kelly_checks for s in sleeves)} recomputes")
    else:
        print(f"Kelly: DISABLED (kelly_policy.ENABLED=False) — every bar at "
              f"{kelly_policy.NEUTRAL}x, {sum(s.kelly_checks for s in sleeves)} "
              f"no-op calls")
    print(f"Decay entries:{sum(s.decay_events for s in sleeves)}")
    # Printed unconditionally: a run's venue is not recoverable from the numbers,
    # and quoting an OANDA-sized figure for the prop book is the exact defect this
    # flag was added to close.
    print(f"Venue: {venue} volume specs"
          + (" — min-lot opens SKIPPED (fix_runner semantics)" if skip_min_lot
             else " — min-lot opens FLOORED (live_test semantics)"))


def main():
    parser = argparse.ArgumentParser(description="Read-only real-sized current-book Oanda counterfactual")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--initial-equity", type=float, default=100000)
    parser.add_argument("--warmup-days", type=int, default=DEFAULT_WARMUP_DAYS)
    parser.add_argument("--min-coverage-days", type=int, default=180,
                        help="fail when a sleeve's instrument has fewer than this many\n                              calendar days of history before --start (default 180)")
    parser.add_argument("--risk", type=float, default=RISK)
    parser.add_argument("--max-risk", type=float, default=MAX_RISK)
    parser.add_argument("--state", default="portfolio_state.json")
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--csv")
    parser.add_argument("--venue", choices=("oanda", "ctrader"), default="oanda",
                        help="volume minimums to size against. 'oanda' = the paper book; "
                             "'ctrader' = the PROP book (required for any prop risk number)")
    parser.add_argument("--charge-swap", action="store_true",
                        help="charge measured rollover swap (default OFF — every "
                             "figure this file has ever printed is GROSS of swap)")
    parser.add_argument("--weekend-flat", default="off",
                        help="close positions at the Friday close. The sleeve is "
                             "NOT re-opened on Monday — live only enters on a "
                             "signal CHANGE, so it stays flat until the next flip")
    parser.add_argument("--roll-flat", default="off",
                        help="close before the 21:00 roll and reopen after, paying a "
                             "full spread per held day INSTEAD of that day's swap")
    parser.add_argument("--tee-swap-free", action="store_true",
                        help="COUNTERFACTUAL, NOT EXECUTABLE: orders on .t symbols "
                             "are REJECTED (tested 2026-08-11). Prices what "
                             "swap-free would be worth; nothing more. "
                             "Zeroes the swap on the seven .t listings the account "
                             "carries. Spread is deliberately left at the PLAIN "
                             "listing's, which is conservative — .t measured "
                             "tighter on 4 of 5 instruments")
    parser.add_argument("--charge-spread", action="store_true",
                        help="charge spread+commission on every entry and exit, at "
                             "pipeline_utils.apply_costs' half/half convention. "
                             "REQUIRED to price --monday-reentry honestly: the "
                             "weekly round trip is otherwise free")
    parser.add_argument("--monday-reentry", action="store_true",
                        help="re-open at the Sunday reopen instead of waiting for a "
                             "flip. Models the DEPLOYED runner (2026-08-17, "
                             "WEEKEND_FLAT_REENTRY=1); omit it to model REENTRY=0. "
                             "Default off, so the baseline output is unchanged. "
                             "UPPER BOUND: the pod reopens 00:15 UTC Monday, ~3.25h "
                             "after the Sunday open this fills at")
    parser.add_argument("--neutralise-decay", action="store_true",
                        help="pin decay at 1.0. REQUIRED for any overlay comparison: "
                             "decay reads this simulator's own closed trades, so an "
                             "overlay otherwise scores its own feedback loop")
    parser.add_argument("--respect-state-decay", action="store_true",
                        help="apply the state file's decay_kelly_scale multipliers "
                             "(the deployed rule) instead of this run's own 30-trade decay")
    parser.add_argument("--no-skip-min-lot", action="store_true",
                        help="under --venue ctrader, FLOOR to the minimum lot (live_test "
                             "semantics) instead of SKIPPING the open the way fix_runner does")
    args = parser.parse_args()
    # fix_runner ALWAYS skips, so skipping is the default for the prop venue and
    # has to be opted out of, not into.
    skip = args.venue == "ctrader" and not args.no_skip_min_lot
    sleeves = load_sleeves(args.start, args.end, args.warmup_days, args.state, args.allow_partial,
                           args.min_coverage_days)
    result = simulate(sleeves, args.start, args.end, args.initial_equity, args.risk, args.max_risk,
                      args.venue, skip, args.charge_swap, args.weekend_flat,
                      args.neutralise_decay, args.monday_reentry, args.charge_spread,
                      args.tee_swap_free, args.roll_flat,
                      respect_state_decay=args.respect_state_decay)
    if result.empty:
        raise RuntimeError("no evaluation bars")
    report(result, sleeves, args.initial_equity, args.venue, skip,
           args.charge_swap, args.weekend_flat, args.neutralise_decay,
           args.monday_reentry, args.charge_spread,
                      args.tee_swap_free, args.roll_flat)
    if args.csv:
        result.to_csv(args.csv)


if __name__ == "__main__":
    main()
