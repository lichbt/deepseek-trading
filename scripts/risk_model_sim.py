#!/usr/bin/env python3
"""Replay the current prop book with a PLUGGABLE risk model.

WHY THIS EXISTS. oanda_book_simulator.simulate() hard-codes the sizing decision as
`min(risk * ws * corr * kelly * decay, max_risk)` — one scalar, no account state.
Scoring an account-aware policy (today's budget, cushion above the underwater floor,
distance to the step target) needs that expression to become a callback. This file
is that simulator with exactly one thing changed, plus two things recorded that
nothing in the repo records today.

WHY IT IS NOT A LINEAR RE-WEIGHTING OF A BOOK CSV. cTrader minimums are coarse for FX
(1000 units) and fine for indices (0.01), and fix_runner SKIPS an open outright when
one minimum lot already implies more than MAXRISK. Sizing is therefore a step
function of the risk fraction, not a scale of it — halving the fraction can change
nothing, or can remove a sleeve from the book entirely. Any harness that rescales an
equity curve instead of re-running the sizing path gets that wrong exactly where it
matters.

WHAT IS NEW HERE.

1. INTRADAY FLOATING LOW. Every existing script in this repo is close-to-close;
   stress_book.py says so about itself. The firm measures the daily loss on the
   floating low "at any point during the day", so a close-to-close worst day
   understates the number the account is actually judged on. Two columns are
   emitted because the truth is between them and neither alone is honest:
     intraday_low_cotimed  every open sleeve hits its worst tick simultaneously.
                           A BOUND, not a path. Conservative by construction.
     intraday_low_worst1   only the single worst sleeve dips. A floor on the
                           estimate.
   Quote both or neither.

2. THE GUARD'S REAL COST. When the breaker fires it flattens; live `guard_tick`
   uses `preserve_signal=True` (`--halt-resume wait`, now the default here) so
   sleeves sit flat until a genuine signal flip, while `--halt-resume reopen`
   models the `FLAT(0)` next-bar re-entry arm. Both are modelled on the real
   historical path.

REPRODUCTION IS THE ACCEPTANCE TEST. With every component disabled and guard off,
this must reproduce oanda_book_simulator.simulate() to 1e-6 on every bar. Run
`--check-baseline`. If that fails, nothing else this file prints is worth reading.
"""
import argparse
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import oanda_book_simulator as S
import prop_risk_model as M

# REPO-RELATIVE, deliberately. These pointed at a per-session scratchpad
# (/private/tmp/claude-501/.../fee33f56-.../scratchpad) that stopped existing when
# that session ended, so `--check-baseline` died on FileNotFoundError for anyone who
# ran it bare. An acceptance test the docstring calls load-bearing has to work
# without remembering which session built its inputs.
SCRATCH = Path(__file__).resolve().parent.parent / ".scratch" / "costed"
DEFAULT_SLEEVES = SCRATCH / "sleeves_ctrader.pkl"

COMPONENTS = ("throttle", "budget_gate", "ramp", "endgame", "consistency", "uw_throttle")



def _assert_cache_matches_book(path, allow_stale=False):
    """Refuse to run on a sleeve cache that is not the live book.

    THIS HARNESS DOES NOT READ pipeline.db. Its book comes from the pickle at
    --sleeves, and nothing in this script can rebuild it, so the cache rots
    silently and the numbers stay plausible. Measured 2026-09-03: the pickle was
    still the one built inline on 2026-08-11 — 22 sleeves, USD_CHF entry
    usdchf_auto_20260706_133908_i21 which had been RETIRED on 2026-08-21 —
    against a live book of 23. Every figure this harness produced in between
    described a book that no longer existed, including the 2026-08-17
    BTC/EUR_GBP roll-flat rejection (its evidence records "22 sleeves", the same
    pickle). Relative deltas between arms survived it; absolute returns, pass
    rates and per-instrument carry bills did not.

    Loud by default: a wrong answer that looks right is worse than a refusal.
    Rebuild with scripts/build_sleeve_cache.py, or pass --allow-stale when the
    mismatch is deliberate (comparing against a historical book, say).
    """
    import pickle as _pickle
    import sqlite3 as _sqlite3
    from datetime import datetime as _dt
    try:
        live = {r[0] for r in _sqlite3.connect(str(SCRATCH.parent.parent / 'pipeline.db')).execute(
            "SELECT id FROM strategies WHERE status='paper_trading'")}
        cached = {s.sid for s in _pickle.loads(path.read_bytes())}
    except Exception as exc:                       # never block on a read problem
        print(f"  [cache] could not verify {path.name}: {exc}", file=sys.stderr)
        return
    if cached == live:
        return
    when = _dt.fromtimestamp(path.stat().st_mtime).strftime('%Y-%m-%d')
    msg = (f"SLEEVE CACHE DOES NOT MATCH THE LIVE BOOK\n"
           f"  cache {path} (built {when}): {len(cached)} sleeves\n"
           f"  live pipeline.db paper_trading: {len(live)} sleeves\n"
           f"  only in cache: {sorted(cached - live) or 'none'}\n"
           f"  only in book : {sorted(live - cached) or 'none'}\n"
           f"  rebuild: ./venv/bin/python scripts/build_sleeve_cache.py")
    if allow_stale:
        print(f"  [cache] WARNING, --allow-stale given —\n{msg}", file=sys.stderr)
        return
    raise SystemExit(msg)


def _truncate_frames(sleeves, end):
    """Drop bars after `end`, in place.

    The sanctioned loader fetches only up to its own --end, but the cached sleeve
    blob is built through whatever date build_sleeve_cache was given. Those extra
    bars are not inert: `nxt` (the following bar's date, used for gap/weekend and
    roll-over decisioning) exists for the last in-window bar only because of them,
    so a cache built through "today" drifts from a sanctioned run ending earlier.
    Measured 2026-10-06 for a window ending 2026-08-10 with a cache through
    2026-10-06: 15.0 of end equity (0.011%). Truncating both sides makes the
    harness a function of (book, start, end) rather than of when the cache was cut.
    """
    stamp = pd.Timestamp(end)
    for s in sleeves:
        keep = (s.frame["date"] <= stamp).values
        s.frame = s.frame.loc[keep].reset_index(drop=True)
        if s.quote_to_usd is not None:
            s.quote_to_usd = s.quote_to_usd.loc[keep].reset_index(drop=True)
        if isinstance(s.atr, pd.Series):
            s.atr = s.atr.loc[keep].reset_index(drop=True)
    return sleeves

def _warn_short_warmup(sleeves, start):
    """Mirror the sanctioned loader's coverage guard, for the CACHE's front edge.

    The blob's frames begin wherever build_sleeve_cache fetched from, so a run whose
    --start post-dates that by less than DEFAULT_WARMUP_DAYS warms indicators, Kelly
    and decay on 15 months instead of five years. Silent, and it moves the numbers:
    measured 2026-10-06 at --risk 0.0125 over 2020-08+, a cache built for
    --start 2024-01-01 drifts 1,149 (0.9%) of end equity from the sanctioned book.
    Rebuild with scripts/build_sleeve_cache.py --start <this run's start>.
    """
    stamp = pd.Timestamp(start)
    short = [(s.sid, int((stamp - s.frame["date"].iloc[0]).days)) for s in sleeves]
    short = [(sid, cov) for sid, cov in short if cov < S.DEFAULT_WARMUP_DAYS]
    if not short:
        return
    print("  COVERAGE WARNING — %d sleeve(s) under %dd of pre-start history:"
          % (len(short), S.DEFAULT_WARMUP_DAYS))
    for sid, cov in short:
        print("    %-38s %5dd" % (sid, cov))
    print("  warmup will differ from oanda_book_simulator; rebuild the cache with")
    print("  scripts/build_sleeve_cache.py --start %s" % start)


def _apply_knobs(cfg, knobs):
    """`--knob field=value` overrides on RiskConfig, for policy sweeps.

    The components' thresholds (ramp_max, throttle_start, endgame_band, ...) are
    dataclass fields with defaults; sweeping them previously meant editing this
    file. Coercion follows the field's current type, and an unknown name is fatal
    (a typo'd knob that silently does nothing is indistinguishable from a policy
    with no effect).
    """
    if not knobs:
        return cfg
    from dataclasses import fields, replace
    types = {f.name: type(getattr(cfg, f.name)) for f in fields(cfg)}
    changes = {}
    for raw in knobs:
        if "=" not in raw:
            raise SystemExit("bad --knob %r, want field=value" % raw)
        key, val = (part.strip() for part in raw.split("=", 1))
        if key not in types:
            raise SystemExit("unknown RiskConfig field %r for --knob" % key)
        if key in COMPONENTS or key.endswith("_enabled"):
            raise SystemExit("use --components for %r, not --knob" % key)
        cur = getattr(cfg, key)
        if isinstance(cur, bool):
            changes[key] = val.lower() in ("1", "true", "yes", "on")
        elif isinstance(cur, int):
            changes[key] = int(val)
        elif isinstance(cur, float):
            changes[key] = float(val)
        else:
            changes[key] = val
    print("  policy knobs: %s" % ", ".join("%s=%s" % kv for kv in sorted(changes.items())))
    return replace(cfg, **changes)


def config_from(base_risk=0.005, max_risk=0.02, halt_fraction=0.80,
                components=(), **kw):
    """RiskConfig with the named components enabled and nothing else."""
    flags = {"%s_enabled" % c: (c in components) for c in COMPONENTS}
    return M.RiskConfig(base_risk=base_risk, max_risk=max_risk,
                        halt_fraction=halt_fraction, **flags, **kw)


def _units_from_fraction(fraction, equity, atr_value, stop_mult, quote_to_usd,
                         instrument, cfg, venue, skip_min_lot):
    """The tail of oanda_book_simulator.risk_units, with the fraction supplied.

    The min-lot skip gates on cfg.max_risk and NOT on `fraction`, because that is
    what fix_runner does: it asks whether one minimum lot exceeds the per-trade
    ceiling, not whether it exceeds this particular trade's sized risk.
    """
    if not np.isfinite(atr_value) or atr_value <= 0 or quote_to_usd <= 0:
        return 0.0
    if not np.isfinite(fraction) or fraction <= 0:
        return 0.0
    units = equity * fraction / (stop_mult * atr_value * quote_to_usd)
    if instrument is None:
        return units
    if skip_min_lot and venue == "ctrader":
        if S.min_lot_implied_risk(instrument, stop_mult, atr_value, equity,
                                  quote_to_usd) > cfg.max_risk:
            return 0.0
    return S._clamp_units(units, instrument, venue)


def run(cfg, sleeves_blob, start="2024-01-01", end="2026-08-07",
        initial_equity=100000.0, venue="ctrader", skip_min_lot=True,
        guard=True, weight_scale_override=None, record_sleeve_pnl=False,
        charge_swap=False, weekend_flat="off", neutralise_decay=False,
        respect_state_decay=False,
        monday_reentry=False, wf_carry_stop=False, wf_carry_size=False,
        rf_reanchor=False,
        charge_spread=False, tee_swap_free=False,
        roll_flat="off", halt_resume="wait", swap_pct_override=None):
    """-> (DataFrame, summary dict). Mirrors oanda_book_simulator.simulate().

    `sleeves_blob` is PICKLED BYTES, not a list: simulate() mutates Sleeve objects,
    so each run must start from its own copy or configs silently contaminate each
    other through carried positions, Kelly windows and decay state.
    """
    sleeves = pickle.loads(sleeves_blob)
    sleeves = _truncate_frames(sleeves, end)
    _warn_short_warmup(sleeves, start)
    if weight_scale_override:
        for s in sleeves:
            if s.sid in weight_scale_override:
                s.weight_scale = weight_scale_override[s.sid]

    ts_start = pd.Timestamp(start)
    ts_end = pd.Timestamp(end)

    # Pre-index each sleeve's dates and extract contiguous numpy arrays once
    # before the bar loop (eliminates O(T*S*T) set(frame.date) rebuilds, boolean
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
            weekend_flat != "off" and S._weekend_flat_applies(weekend_flat, s.instrument),
            roll_flat != "off" and charge_swap and S._roll_flat_applies(roll_flat, s.instrument),
        )

    timestamps = sorted(bar_map)
    equity = float(initial_equity)
    realized_balance = float(initial_equity)
    step_start = float(initial_equity)
    acct_peak = float(initial_equity)   # EOD high-water mark, carries across steps
    step = 1
    best_day_profit = 0.0
    step_days = {}
    daily = []
    halts_daily = 0
    halted_total = False
    day_index = 0

    for ts in timestamps:
        in_evaluation = ts >= ts_start
        bar_entries = bar_map[ts]
        pre_equity = equity
        pre_balance = realized_balance
        # The5ers daily base: max(realized balance, equity) at midnight roll.
        day_base = max(pre_balance, pre_equity)
        pnl = 0.0
        realized_delta = 0.0
        adverse = []
        bar_pnl = {}
        directions = {s.sid: s.direction for s in sleeves}
        is_thursday = ts.weekday() == 3
        # Snapshot bar-open open risk-to-stop BEFORE any sleeve simulates bar i,
        # eliminating intrabar look-ahead (alphabetically earlier sleeves' EOD
        # marks or intraday stop-outs cannot leak into later sleeves' open checks).
        bar_open_risk_usd = {
            s.sid: (max(0.0, s.direction * ((s.mark or s.entry) - s.stop))
                    * s.units * s.markq)
            for s in sleeves
            if s.direction and s.units and s.stop
        }

        state = M.AccountState(
            equity=pre_equity, initial_balance=float(initial_equity),
            step_start_balance=step_start, day_base=day_base,
            day_low=pre_equity, step=step, best_day_profit=best_day_profit,
            peak_equity=acct_peak)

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

            if i % S.KELLY_RECOMPUTE == 0:
                sleeve.kelly = S.kelly_multiplier(sleeve.active_returns)
                sleeve.kelly_checks += 1
            if respect_state_decay:
                # The deployed rule: a flat multiplier baked into the state file,
                # exactly what fix_runner.size_units multiplies. It must NOT be
                # recomputed from this run's closed trades — production does not.
                sleeve.decay = getattr(sleeve, "state_decay", 1.0)
            elif neutralise_decay:
                # Pinned for overlay comparisons: decay reads this run's OWN
                # closed trades, a feedback loop that does not exist live.
                sleeve.decay = 1.0
            else:
                sleeve.decay, sleeve.last_decay_check = S.decay_multiplier(
                    sleeve.closed_returns, ts, sleeve.last_decay_check, sleeve.decay)

            # Execute bar i-1 signal flips at bar i OPEN, BEFORE simulating bar i's
            # intrabar adverse excursion, stop check, and close mark.
            bar_ref = prev_close
            open_net = 0.0
            c_entry = 0.0
            intrabar_adv = 0.0
            c_stop = 0.0
            had_exposure = bool(sleeve.direction)
            target = int(sig_arr[i - 1])
            prev_target_before = sleeve.prev_target
            flipped = prev_target_before is None or target != prev_target_before
            if flipped and target != sleeve.direction:
                if sleeve.direction:
                    gap_move = sleeve.direction * (row_open - prev_close) * sleeve.units * q2u_open
                    pnl += gap_move
                    sleeve.pnl += gap_move
                    bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + gap_move
                    open_net += gap_move
                    c_exit = 0.0
                    sleeve.closed_returns.append(
                        sleeve.direction * (row_open - sleeve.entry) / sleeve.entry)
                    if charge_spread:
                        sp = -S._half_spread(sleeve.instrument, sleeve.units,
                                             row_open, q2u_open)
                        cm = -S._commission(sleeve.instrument, sleeve.units,
                                            row_open, q2u_open, venue, 1)
                        c_exit = sp + cm
                        pnl += c_exit; sleeve.pnl += c_exit
                        bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + c_exit
                        open_net += c_exit
                        if in_evaluation:
                            sleeve.spread_paid += sp; sleeve.comm_paid += cm
                    if in_evaluation:
                        realized_delta += sleeve.unrealized + gap_move + c_exit
                    sleeve.unrealized = 0.0
                bar_open_risk_usd.pop(sleeve.sid, None)
                sleeve.units = sleeve.direction = 0
                admitted = True
                if target:
                    corr = 0.5 if any(directions.get(p) == target
                                      for p in sleeve.peers) else 1.0
                    atr_value = float(atr_arr[i - 1])
                    fraction = M.size_fraction(
                        state, cfg, weight_scale=sleeve.weight_scale,
                        corr_scale=corr, kelly=sleeve.kelly, decay=sleeve.decay)
                    units = _units_from_fraction(
                        fraction, pre_equity, atr_value, sleeve.stop_mult, q2u_open,
                        sleeve.instrument, cfg, venue, skip_min_lot)
                    carried = getattr(sleeve, 'wf_carry', None)
                    wf_stopped = False
                    cand_entry = row_open
                    cand_stop = cand_entry - target * sleeve.stop_mult * atr_value
                    if carried and carried[3] == target:
                        c_stop_px, c_entry_px, c_units, _ = carried
                        if ((target > 0 and row_open <= c_stop_px)
                                or (target < 0 and row_open >= c_stop_px)):
                            sleeve.wf_carry = None
                            wf_stopped = True
                        else:
                            cand_stop, cand_entry = c_stop_px, c_entry_px
                            if wf_carry_size:
                                units = c_units
                    if not wf_stopped and units:
                        # Check admit_open on ACTUAL rounded-unit risk-to-stop
                        # against bar-open risk snapshot (strictly causal).
                        actual_stop_risk = (
                            max(0.0, target * (row_open - cand_stop))
                            * units * q2u_open / max(pre_equity, 1e-9)
                        )
                        open_risk_frac = sum(bar_open_risk_usd.values()) / max(pre_equity, 1e-9)
                        admitted = M.admit_open(
                            actual_stop_risk, state, cfg,
                            open_risk_fraction=open_risk_frac,
                        )
                        if admitted:
                            bar_open_risk_usd[sleeve.sid] = actual_stop_risk * pre_equity
                            sleeve.wf_carry = None
                            sleeve.direction, sleeve.units = target, units
                            sleeve.entry, sleeve.stop = cand_entry, cand_stop
                            sleeve.unrealized = 0.0
                            sleeve.entries += 1
                            bar_ref = row_open
                            had_exposure = True
                            if charge_spread:
                                sp = -S._half_spread(sleeve.instrument, units,
                                                     row_open, q2u_open)
                                cm = -S._commission(sleeve.instrument, units,
                                                    row_open, q2u_open, venue, 1)
                                c = sp + cm
                                pnl += c; sleeve.pnl += c
                                bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + c
                                c_entry += c
                                if in_evaluation:
                                    sleeve.spread_paid += sp; sleeve.comm_paid += cm
                                    realized_delta += c
                            if sleeve.decay == 0.5:
                                sleeve.decay_events += 1
                    else:
                        sleeve.wf_carry = None
                # Match live fix_runner: advance prev_target only when not
                # rejected by admit_open, so a cap-blocked signal retries next bar.
                if admitted:
                    sleeve.prev_target = target
            else:
                sleeve.prev_target = target

            if sleeve.direction:
                # Adverse excursion includes gap-through-stop (open past stop
                # fills at open) and same-bar new entries (measured from bar_ref).
                if sleeve.direction > 0:
                    worst_px = max(row_low, min(row_open, float(sleeve.stop)))
                    adv = min(0.0, worst_px - bar_ref)
                else:
                    worst_px = min(row_high, max(row_open, float(sleeve.stop)))
                    adv = min(0.0, bar_ref - worst_px)
                intrabar_adv = adv * sleeve.units * q2u_close

                stopped = False
                exit_price = row_close
                if sleeve.direction > 0 and row_low <= sleeve.stop:
                    exit_price = min(row_open, float(sleeve.stop))
                    stopped = True
                elif sleeve.direction < 0 and row_high >= sleeve.stop:
                    exit_price = max(row_open, float(sleeve.stop))
                    stopped = True
                move = sleeve.direction * (exit_price - bar_ref) * sleeve.units * q2u_close
                pnl += move
                sleeve.pnl += move
                bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + move
                sleeve.active_returns.append(
                    sleeve.direction * (exit_price - bar_ref) / bar_ref)
                if stopped:
                    sleeve.closed_returns.append(
                        sleeve.direction * (exit_price - sleeve.entry) / sleeve.entry)
                    if charge_spread:
                        sp = -S._half_spread(sleeve.instrument, sleeve.units,
                                             exit_price, q2u_close)
                        cm = -S._commission(sleeve.instrument, sleeve.units,
                                            exit_price, q2u_close, venue, 1)
                        c = sp + cm
                        pnl += c; sleeve.pnl += c
                        bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + c
                        c_stop += c
                        if in_evaluation:
                            sleeve.spread_paid += sp; sleeve.comm_paid += cm
                    if in_evaluation:
                        realized_delta += sleeve.unrealized + move + c_stop
                    sleeve.unrealized = 0.0
                    sleeve.units = sleeve.direction = 0
                elif in_evaluation:
                    sleeve.unrealized += move

            if had_exposure:
                sleeve_adv = min(0.0, open_net, open_net + c_entry + intrabar_adv + c_stop)
                adverse.append(sleeve_adv)

            # WEEKEND FLAT and SWAP — same semantics as oanda_book_simulator, and
            # they have to stay identical or --check-baseline stops meaning
            # anything. The THURSDAY-stamped bar is the Friday session (OANDA
            # stamps a daily bar with its START and there is no Friday- or
            # Saturday-stamped bar), and prev_target is deliberately NOT touched,
            # so no Monday re-entry is taken on an unchanged signal.
            gap_days = int((dates_list[i + 1] - ts).days) if i + 1 < n_bars else 0
            if wf_ok and sleeve.direction and is_thursday:
                sleeve.closed_returns.append(
                    sleeve.direction * (row_close - sleeve.entry) / sleeve.entry)
                c_wf = 0.0
                if charge_spread:
                    sp = -S._half_spread(sleeve.instrument, sleeve.units,
                                         row_close, sleeve.markq)
                    cm = -S._commission(sleeve.instrument, sleeve.units,
                                        row_close, sleeve.markq, venue, 1)
                    c_wf = sp + cm
                    pnl += c_wf; sleeve.pnl += c_wf
                    bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + c_wf
                    if in_evaluation:
                        sleeve.spread_paid += sp; sleeve.comm_paid += cm
                if wf_carry_stop and sleeve.direction:
                    sleeve.wf_carry = (sleeve.stop, sleeve.entry, sleeve.units,
                                       sleeve.direction)
                if in_evaluation:
                    realized_delta += sleeve.unrealized + c_wf
                sleeve.unrealized = 0.0
                sleeve.units = sleeve.direction = 0
                if monday_reentry:
                    sleeve.prev_target = 0
            if rf_ok and sleeve.direction and sleeve.units:
                sp = -(2.0 * S._half_spread(sleeve.instrument, sleeve.units,
                                            row_close, sleeve.markq))
                cm = -S._commission(sleeve.instrument, sleeve.units,
                                    row_close, sleeve.markq, venue, 2)
                c = sp + cm
                pnl += c; sleeve.pnl += c
                bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + c
                if in_evaluation:
                    sleeve.spread_paid += sp; sleeve.comm_paid += cm
                    realized_delta += sleeve.unrealized + c
                    sleeve.unrealized = 0.0
                if rf_reanchor:
                    nxt_atr = float(atr_arr[i]) if i < len(atr_arr) else None
                    if nxt_atr and nxt_atr > 0:
                        sleeve.entry = row_close
                        sleeve.stop = (sleeve.entry
                                       - sleeve.direction * sleeve.stop_mult * nxt_atr)
                        corr_r = 0.5 if any(directions.get(p) == sleeve.direction
                                            for p in sleeve.peers) else 1.0
                        q2u_r = q2u_open
                        frac_r = M.size_fraction(
                            state, cfg, weight_scale=sleeve.weight_scale,
                            corr_scale=corr_r, kelly=sleeve.kelly, decay=sleeve.decay)
                        u_r = _units_from_fraction(
                            frac_r, pre_equity, nxt_atr, sleeve.stop_mult, q2u_r,
                            sleeve.instrument, cfg, venue, skip_min_lot)
                        if u_r:
                            sleeve.units = u_r
            elif charge_swap and sleeve.direction and sleeve.units:
                cost = S.swap_charge(sleeve.instrument, sleeve.units,
                                     row_close, sleeve.markq,
                                     gap_days, gap_days >= 3, tee_swap_free,
                                     swap_pct_override=swap_pct_override)
                pnl += cost
                sleeve.pnl += cost
                bar_pnl[sleeve.sid] = bar_pnl.get(sleeve.sid, 0.0) + cost
                if in_evaluation:
                    sleeve.swap_paid += cost
                    realized_delta += cost

        if not in_evaluation:
            continue

        equity += pnl
        realized_balance += realized_delta
        low_cotimed = pre_equity + sum(adverse)
        low_worst1 = pre_equity + (min(adverse) if adverse else 0.0)
        halted = ""

        if guard:
            # Judge daily against day_base = max(realized_balance, pre_equity)
            # and total against acct_peak (underwater drawdown).
            verdict = M.halt_decision(equity, day_base, acct_peak, cfg,
                                      day_low=low_cotimed, total_low=low_cotimed)
            if verdict == "total":
                halted, halted_total = "total", True
            elif verdict == "daily":
                halt_level = day_base * (1.0 - cfg.daily_limit * cfg.halt_fraction)
                halt_level -= cfg.guard_lag_pp * day_base
                equity = halt_level
                pnl = equity - pre_equity
                realized_balance = equity
                halts_daily += 1
                halted = "daily"
                for s in sleeves:
                    s.units = s.direction = 0
                    s.unrealized = 0.0
                    if halt_resume == "reopen":
                        s.prev_target = 0

        r_init = r_stop = 0.0
        for s in sleeves:
            if not s.direction or not s.units or not s.stop:
                continue
            r_init += s.units * abs(s.entry - s.stop) * s.markq
            r_stop += max(0.0, s.direction * (s.mark - s.stop)) * s.units * s.markq

        best_day_profit = max(best_day_profit, pnl)
        daily.append((ts, equity, pnl, r_init / equity, r_stop / equity,
                      low_cotimed, low_worst1, day_base, realized_balance,
                      halted, step, bar_pnl))
        day_index += 1

        acct_peak = max(acct_peak, equity)

        if halted_total:
            break

        post = M.AccountState(equity=equity, initial_balance=float(initial_equity),
                              step_start_balance=step_start, day_base=day_base,
                              day_low=low_cotimed, step=step,
                              best_day_profit=best_day_profit,
                              peak_equity=acct_peak)
        if step <= len(cfg.step_targets) and M.step_passed(post, cfg):
            step_days["step_%d_day" % step] = day_index
            nxt = M.begin_step(post, cfg)
            step, step_start, best_day_profit = nxt.step, nxt.step_start_balance, 0.0

    result = pd.DataFrame(daily, columns=[
        "date", "equity", "pnl", "open_risk_initial", "open_risk_to_stop",
        "intraday_low_cotimed", "intraday_low_worst1", "day_base",
        "realized_balance", "halted", "step", "_sleeve_pnl",
    ]).set_index("date")

    if record_sleeve_pnl:
        # One column per sleeve, in UNITS OF EQUITY AT THE BAR OPEN (pre_equity),
        # so the columns sum directly to the book's close-to-close return pnl/pre_equity.
        pre_eq = result.equity - result.pnl
        sids = sorted({k for d in result._sleeve_pnl for k in d})
        for sid in sids:
            result["r__" + sid] = [d.get(sid, 0.0) for d in result._sleeve_pnl] / pre_eq
    result = result.drop(columns=["_sleeve_pnl"])

    summary = _summarise(result, sleeves, initial_equity, cfg)
    summary.update(step_days)
    summary["n_halts_daily"] = halts_daily
    summary["halted_total"] = halted_total
    summary["step_1_day"] = step_days.get("step_1_day")
    summary["step_2_day"] = step_days.get("step_2_day")
    summary["swap_paid"] = float(sum(s.swap_paid for s in sleeves))
    summary["spread_paid"] = float(sum(s.spread_paid for s in sleeves))
    summary["comm_paid"] = float(sum(s.comm_paid for s in sleeves))
    # Per-instrument attribution. The reconciliation gate for any per-sleeve
    # verdict: these three dicts MUST sum to the three totals above, or a cost is
    # leaking somewhere the attribution cannot see.
    per_inst = {}
    for s in sleeves:
        # NOT sleeve.pnl_eval: this harness never accumulates the price move into
        # it (only oanda_book_simulator.simulate does), so it is identically zero
        # here and would read as "this sleeve made nothing". Per-sleeve P&L comes
        # from record_sleeve_pnl=True, which is the sanctioned path.
        d = per_inst.setdefault(s.instrument, {"swap": 0.0, "spread": 0.0,
                                               "comm": 0.0, "entries": 0,
                                               "sleeves": 0})
        d["swap"] += s.swap_paid
        d["spread"] += s.spread_paid
        d["comm"] += s.comm_paid
        d["entries"] += s.entries
        d["sleeves"] += 1
    summary["per_instrument"] = per_inst
    # TWO DIFFERENT THINGS, and conflating them reads as a modelling gap when it is
    # a venue fact. `not_offered` is not on the venue at all — ctrader_symbols.json
    # lists CORN/SOYBN/WHEAT under "unroutable", and _clamp_units returns 0.0 for
    # anything absent from the spec, so such a sleeve takes ZERO entries and has
    # nothing to cost. Its portfolio weight is still allocated, so it is dead risk
    # on the prop book (freed risk is dropped, never redistributed).
    # `uncosted_commission` is the real gap: offered and traded, but with no entry
    # on the broker's card, so its commission is silently 0.
    #
    # `uncosted_swap` is the SAME gap on the other leg, and it was invisible here
    # until 2026-08-14: swap_charge() returns 0.0 for any instrument in neither
    # SWAP_PER_UNIT_DAY nor SWAP_PCT_NOTIONAL_DAY, so such a sleeve is backtested
    # CARRY-FREE BY OMISSION rather than by measurement. NATGAS_USD is the live
    # case — routable on The5ers (symbol_id 132), 2,876 candidates generated, one
    # already deployed and retired, and no swap rate anywhere in the repo. Only
    # oanda_book_simulator.report() named these; this harness did not, so a
    # --charge-swap run here read as fully costed when one leg was empty.
    #
    # Filtered to instruments actually ON the venue, exactly as the commission set
    # is: an unroutable sleeve takes zero entries, so it has no carry to miss and
    # naming it would bury the real gap in noise.
    held = {s.instrument for s in sleeves}
    if venue == "ctrader":
        import ctrader_costs as _cc
        spec = S._ct_spec()
        summary["not_offered"] = sorted(i for i in held if i not in spec)
        summary["uncosted_commission"] = sorted(
            i for i in held if i in spec and not _cc.is_commission_costed(i))
        summary["uncosted_swap"] = sorted(
            i for i in held if i in spec and not _cc.is_swap_costed(i))
    else:
        summary["not_offered"] = []
        summary["uncosted_commission"] = []
        summary["uncosted_swap"] = sorted(i for i in held if i not in swap_costed)
    return result, summary


def _summarise(result, sleeves, initial_equity, cfg):
    if result.empty:
        return {"bars": 0}
    prev_eq = result.equity.shift(1).fillna(initial_equity)
    returns = result.pnl / prev_eq
    vol = returns.std() * np.sqrt(252)
    dd = result.equity / result.equity.cummax() - 1
    # The intraday low is measured against the DAY BASE, which is what the firm
    # compares it to — not against the running equity peak.
    intraday_ret = result.intraday_low_cotimed / result.day_base - 1.0
    intraday_ret1 = result.intraday_low_worst1 / result.day_base - 1.0
    return {
        "bars": int(len(result)),
        "base_risk": cfg.base_risk,
        "max_risk": cfg.max_risk,
        "halt_fraction": cfg.halt_fraction,
        "end_equity": float(result.equity.iloc[-1]),
        "total_return": float(result.equity.iloc[-1] / initial_equity - 1.0),
        "sharpe": float(returns.mean() * 252 / vol) if vol else float("nan"),
        "max_dd": float(dd.min()),
        "worst_day_close": float(returns.min()),
        "worst_day_intraday": float(intraday_ret.min()),
        "worst_day_intraday_worst1": float(intraday_ret1.min()),
        "days_past_halt_intraday": int((intraday_ret <= -cfg.daily_limit * cfg.halt_fraction).sum()),
        "days_past_wall_intraday": int((intraday_ret <= -cfg.daily_limit).sum()),
        "entries": int(sum(s.entries for s in sleeves)),
    }


def check_baseline(blob, start, end, venue, skip_min_lot, tol=1e-6):
    """Components off + guard off must reproduce the sanctioned simulator exactly.

    THE REFERENCE IS BUILT HERE, IN PROCESS, from the SAME pickled sleeves the
    harness runs. It used to be a CSV (.scratch/costed/baseline_005.csv) and that
    was the bug: a snapshot goes stale the moment the book, the loader or any
    default moves, so the test reports FAIL for a reason with nothing to do with
    the code under test. Measured 2026-10-06: the stored baseline ended at
    141,088.61 while the sanctioned simulator on the current book ends 132,016.99
    — an 11,900 (8.4%) gap reported as a harness defect. The actual harness defect
    was smaller and elsewhere: the sleeve cache had been built with
    --warmup-days 400 against the loader's 1825, which shifts ATR/Kelly/decay at
    the window start and cost 808 by the end. Warmups matched, this returns 0.0.

    Sleeves are re-loaded from the pickle instead of shared: simulate() mutates
    them (units, direction, Kelly window, decay clock), so one copy would hand the
    harness the reference's carried positions.
    """
    cfg = config_from(0.005, 0.02, 0.80, components=())
    base = S.simulate(_truncate_frames(pickle.loads(blob), end), start, end,
                      initial_equity=100000.0,
                      risk=0.005, max_risk=0.02, venue=venue,
                      skip_min_lot=skip_min_lot)
    result, summary = run(cfg, blob, start, end, 100000.0, venue, skip_min_lot,
                          guard=False)
    if len(base) != len(result):
        print("FAIL bar count: sanctioned %d vs harness %d" % (len(base), len(result)))
        return False
    worst = float(np.max(np.abs(result.equity.values - base.equity.values)))
    print("reference           oanda_book_simulator.simulate(), same sleeves, in-process")
    print("window              %s -> %s (no stored CSV can go stale here)" % (start, end))
    print("bars                %d" % len(base))
    print("max abs equity diff %.6e  (tolerance %.0e)" % (worst, tol))
    print("worst day  sanctioned %.4f%%   harness %.4f%%"
          % (100 * (base.pnl / base.equity.shift(1).fillna(100000)).min(),
             100 * summary["worst_day_close"]))
    print("end equity sanctioned %.2f   harness %.2f"
          % (base.equity.iloc[-1], summary["end_equity"]))
    ok = worst <= tol
    print("REPRODUCTION: %s" % ("PASS" if ok else "FAIL"))
    return ok

def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sleeves", default=str(DEFAULT_SLEEVES))
    p.add_argument("--start", default="2024-01-01")
    p.add_argument("--end", default="2026-08-07")
    p.add_argument("--risk", type=float, default=0.005)
    p.add_argument("--max-risk", type=float, default=0.02)
    p.add_argument("--halt-fraction", type=float, default=0.80)
    p.add_argument("--venue", choices=("oanda", "ctrader"), default="ctrader")
    p.add_argument("--no-skip-min-lot", action="store_true")
    p.add_argument("--knob", action="append", default=[], metavar="FIELD=VALUE",
                   help="override a RiskConfig policy field (e.g. ramp_max=1.5); "
                        "repeatable")
    p.add_argument("--components", default="",
                   help="comma-separated subset of: " + ",".join(COMPONENTS))
    p.add_argument("--guard", choices=("on", "off"), default="on")
    p.add_argument("--charge-swap", action="store_true",
                   help="charge measured rollover swap (default OFF)")
    p.add_argument("--weekend-flat", default="off",
                   help="flat at the Friday close, NO Monday re-entry")
    p.add_argument("--tee-swap-free", action="store_true",
                   help="COUNTERFACTUAL, NOT EXECUTABLE — orders on .t symbols are "
                        "REJECTED (tested 2026-08-11). Zeroes swap on the seven .t "
                        "listings to price what swap-free WOULD be worth")
    p.add_argument("--charge-spread", action="store_true",
                   help="charge spread+commission on every entry and exit")
    p.add_argument("--roll-flat", default="off",
                   help="close before the 21:00 roll and reopen after: pay a "
                   "'off' | 'all' | 'indices' | a comma-separated instrument "
                   "set, where 'indices' expands (e.g. 'indices,XAU_USD'). "
                   "Roll-flat only WINS where carry/day exceeds one round trip: "
                   "measured NAS100 17.94x, DE30 2.78x, XAU 2.43x, SPX500 1.44x, "
                   "XAG 1.39x, XCU 1.28x, but ETH 0.85x, BTC 0.65x and all FX "
                   "BELOW 1.0 — applying it there LOSES money. "
                        "round trip instead of the day's carry (needs "
                        "--charge-swap)")
    p.add_argument("--monday-reentry", action="store_true",
                   help="re-open at the Sunday reopen — models the DEPLOYED "
                        "WEEKEND_FLAT_REENTRY=1 runner (default off here, so the "
                        "baseline is unchanged); omit it to model REENTRY=0")
    p.add_argument("--wf-carry-stop", action="store_true",
                   help="COUNTERFACTUAL: on a --monday-reentry, resume the Friday "
                        "stop/entry/units instead of recomputing them, when the "
                        "signal is unchanged. Live does NOT do this (fix_runner "
                        "carries only for roll-flat); this prices whether it should")
    p.add_argument("--rf-reanchor", action="store_true",
                   help="COUNTERFACTUAL: re-anchor a roll-flat sleeve's stop to the "
                        "next bar on every nightly close, which is what live did "
                        "BEFORE 5acb588. Default off = position left intact, which "
                        "is both the documented contract and what live does now")
    p.add_argument("--wf-carry-size", action="store_true",
                   help="with --wf-carry-stop, also resume the Friday SIZE instead "
                        "of re-sizing to Monday's ATR")
    p.add_argument("--neutralise-decay", action="store_true",
                   help="pin decay at 1.0 — required for overlay comparisons")
    p.add_argument("--respect-state-decay", action="store_true",
                   help="apply the state file's decay_kelly_scale multipliers (the "
                        "deployed rule) instead of this run's own 30-trade decay")
    p.add_argument("--csv")
    p.add_argument("--json")
    p.add_argument("--halt-resume", choices=("reopen", "wait"), default="wait",
                   help="what a daily halt leaves behind. wait = signal preserved, "
                        "flat until it genuinely changes (what live guard_tick does); "
                        "reopen = FLAT(0), the book re-establishes next bar")
    p.add_argument("--check-baseline", action="store_true")
    p.add_argument("--allow-stale", action="store_true",
                   help="run anyway on a cache that does not match the live book")
    args = p.parse_args()

    _assert_cache_matches_book(Path(args.sleeves), args.allow_stale)
    blob = Path(args.sleeves).read_bytes()
    skip = args.venue == "ctrader" and not args.no_skip_min_lot

    if args.check_baseline:
        ok = check_baseline(blob, args.start, args.end, args.venue, skip)
        raise SystemExit(0 if ok else 1)

    comps = tuple(c.strip() for c in args.components.split(",") if c.strip())
    bad = set(comps) - set(COMPONENTS)
    if bad:
        raise SystemExit("unknown component(s): %s" % ", ".join(sorted(bad)))
    cfg = config_from(args.risk, args.max_risk, args.halt_fraction, comps)
    cfg = _apply_knobs(cfg, args.knob)
    result, summary = run(cfg, blob, args.start, args.end, 100000.0, args.venue,
                          skip, guard=(args.guard == "on"),
                          charge_swap=args.charge_swap,
                          weekend_flat=args.weekend_flat,
                          neutralise_decay=args.neutralise_decay,
                          respect_state_decay=args.respect_state_decay,
                          monday_reentry=args.monday_reentry,
                          wf_carry_stop=args.wf_carry_stop,
                          wf_carry_size=args.wf_carry_size,
                          rf_reanchor=args.rf_reanchor,
                          charge_spread=args.charge_spread,
                          tee_swap_free=args.tee_swap_free,
                          roll_flat=args.roll_flat,
                          halt_resume=args.halt_resume)

    print("venue %s   components %s   guard %s   swap %s   weekend-flat %s"
          "   roll-flat %s%s"
          % (args.venue, ",".join(comps) or "none", args.guard,
             "CHARGED" if args.charge_swap else "not charged",
             args.weekend_flat + ("+monday-reentry" if args.monday_reentry else ""),
             args.roll_flat,
             "   decay PINNED" if args.neutralise_decay else ""))
    for k in ("bars", "end_equity", "total_return", "sharpe", "max_dd",
              "worst_day_close", "worst_day_intraday", "worst_day_intraday_worst1",
              "days_past_halt_intraday", "days_past_wall_intraday",
              "n_halts_daily", "halted_total", "step_1_day", "step_2_day",
              "entries", "swap_paid", "spread_paid", "comm_paid"):
        v = summary.get(k)
        if isinstance(v, float):
            print("  %-26s %s" % (k, ("%.4f" % v) if abs(v) < 100 else ("%.2f" % v)))
        else:
            print("  %-26s %s" % (k, v))
    if summary.get("not_offered"):
        print("  NOT OFFERED on %s — 0 entries, weight allocated but dead: %s"
              % (args.venue, ", ".join(summary["not_offered"])))
    if summary.get("uncosted_commission"):
        print("  UNCOSTED commission (traded, but NOT on the broker card): %s"
              % ", ".join(summary["uncosted_commission"]))
    if args.charge_swap and summary.get("uncosted_swap"):
        # Only under --charge-swap: without it NOTHING is costed and the banner
        # above already says the return is gross of rollover.
        print("  UNCOSTED swap (traded, but NO measured or proxied rate — carry "
              "charged 0, so this arm is GROSS of their rollover): %s"
              % ", ".join(summary["uncosted_swap"]))
    if args.charge_swap or args.charge_spread:
        print("  per instrument      sleeves  entries          swap"
              "        spread          comm")
        for inst, d in sorted(summary["per_instrument"].items(),
                              key=lambda kv: kv[1]["swap"] + kv[1]["comm"]):
            print("    %-16s %5d %8d %13.0f %13.0f %13.0f"
                  % (inst, d["sleeves"], d["entries"], d["swap"], d["spread"],
                     d["comm"]))
    if args.csv:
        result.to_csv(args.csv)
    if args.json:
        Path(args.json).write_text(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
