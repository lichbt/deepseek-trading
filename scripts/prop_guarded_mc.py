#!/usr/bin/env python
"""Two-step prop MC that models the BREAKER and the CONSISTENCY BAR.

This is the sizing script. `prop_realsim_mc` and `prop_twostep_mc` answer "does the
book survive at the sizing it already runs"; this one answers "can we go faster",
which needs two things neither of them has:

1. THE GUARD. fix_runner halts and flattens at PROP_HALT_FRACTION of the daily limit
   (0.80 * 3% = -2.40%). A day that would have closed past that never does. Ignoring
   the breaker made 0.010 look like a 33% DQ; modelling it gives 99.4%.

2. CONSISTENCY AS A RAISED BAR. The5ers formula is
       (best single day profit) / cap = required total profit
   so missing it does NOT disqualify — you keep trading until profit catches up. The
   step is approved when `profit >= max(target, best_day / cap)`, with best_day a
   RUNNING MAX so a new record day pushes the bar out again. Treating it as pass/fail
   is wrong and understates pass rates badly (it produced a bogus 76% for the live
   config on 2026-08-06).

GUARD MODELS, in increasing honesty:
  none      the series as traded.
  perfect   any day past the halt closes exactly at it. Assumes the guard sees the
            move, fires, and all sleeves close with no slippage. NOT attainable.
  slipped   closes at halt minus --slip, for 5-minute sampling lag plus the serial
            cancel_stop/close_position of every open sleeve plus spread on each exit.
  leaky     as slipped, but with probability --p-miss the guard does nothing and the
            full day lands. Covers what a sampled breaker structurally cannot catch:
            a weekend/news gap opening past the level (~20% of book days follow a
            >1-day calendar gap), an equity fetch that throws -> "GUARD INACTIVE this
            tick" (what ALREADY_SUBSCRIBED did until 3c56168), and flatten_all
            aborting a sleeve on an unconfirmed stop cancel.

TWO KNOWN OPTIMISMS, neither fixable with daily bars:
  - Truncation only ever HELPS. The real guard also fires on days that dip past the
    level intraday and would have closed green, locking the halt loss and paying a
    full set of re-entries. Not modelled, so guarded figures beat reality.
  - The consistency numerator here is best NET daily equity gain. The5ers uses GROSS
    winning trades with same-day losers NOT deducted, a larger numerator. Every
    consistency figure is therefore a floor. Stress it by lowering --consistency.

The bootstrap caveat that applies to every MC in this repo is unchanged: resampling
historical days CANNOT produce a day worse than the worst that occurred. A 0.00% DQ
rate means "no resampled day exceeded the observed worst", never "impossible".

Usage:
    ./venv/bin/python scripts/prop_guarded_mc.py \
        --curve 0.005=/tmp/book.csv --curve 0.010=/tmp/book_r10.csv

Curves come from `oanda_book_simulator.py --venue ctrader` — the label is free text
(conventionally the RISK it was run at) and is only used for display.
"""
import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    from fast_kernels import mc_guarded_batch_fast as _mc_guarded_fast
except ImportError:
    _mc_guarded_fast = None

MODES = ("none", "perfect", "slipped", "leaky")


def load(path, intraday="close"):
    """Load daily close returns (and optionally paired intraday-low returns).

    When `intraday` is 'close' (default), returns a 1-D array of close-to-close
    returns `diff(equity) / equity[:-1]`.
    When `intraday` is 'cotimed' or 'worst1', returns a 3-tuple:
      - `close_rets`: true 1-day close-to-close return (`pnl / pre_equity`) for compounding
      - `intra_daily_rets`: `min(intraday_low, equity) / day_base - 1` for the daily guard/wall
      - `intra_eq_rets`: `min(intraday_low, equity) / pre_equity - 1` for underwater total DD
    Keeping daily and equity bases separate avoids double-counting overnight
    floating-loss overhangs into close compounding or total underwater DD.
    """
    df = pd.read_csv(path)
    equity = df["equity"].astype(float).values
    if len(equity) < 50:
        raise SystemExit(f"{path}: only {len(equity)} bars — too short to bootstrap")
    close_rets = np.diff(equity) / equity[:-1]
    if intraday == "close":
        return close_rets
    col = f"intraday_low_{intraday}"
    if col not in df.columns or "day_base" not in df.columns:
        raise SystemExit(f"{path}: --intraday {intraday} requires columns {col!r} and 'day_base'")
    pre_eq = equity[:-1]
    base = df["day_base"].astype(float).values[1:]
    low = df[col].astype(float).values[1:]
    eq_end = equity[1:]
    intra_daily_rets = np.minimum(low / base - 1.0, eq_end / base - 1.0)
    intra_eq_rets = np.minimum(low / pre_eq - 1.0, close_rets)
    return close_rets, intra_daily_rets, intra_eq_rets


class _Acct:
    """Account-level path statistics, carried ACROSS both steps.

    Separate from the step equity because the two answer different questions and
    were conflated once already. run_step resets `equity` to 1.0 at each step —
    correct for the profit target, useless for risk — so drawdown and profit
    factor accumulate here instead, over the whole challenge.

    `max_dd` is the rule: The5ers' max loss is UNDERWATER drawdown — equity <=
    (1 + total) * running peak, i.e. 10% off the high-water mark, which trails up
    with profit (confirmed with the user 2026-11-24; the earlier "static line
    below the initial balance" reading was wrong and made `--total-mode static`
    the default). `low` is kept only for describing the old model.

    Trailing in percent is far harsher than static in dollars: at peak 1.10 the
    floor is 0.99, so a step-2 path that gives back its step-1 gain is out.
    """

    __slots__ = ("equity", "peak", "max_dd", "low", "gain", "loss")

    def __init__(self):
        self.equity = self.peak = self.low = 1.0
        self.max_dd = 0.0
        self.gain = self.loss = 0.0

    def book(self, x):
        prev = self.equity
        self.equity *= 1 + x
        d = self.equity - prev
        if d >= 0:
            self.gain += d
        else:
            self.loss -= d
        self.peak = max(self.peak, self.equity)
        self.max_dd = min(self.max_dd, self.equity / self.peak - 1.0)
        self.low = min(self.low, self.equity)

    @property
    def profit_factor(self):
        """Gross daily gain / gross daily loss. inf when a path never lost a day."""
        return self.gain / self.loss if self.loss else float("inf")


def _sample_indices(n, block, rng, bootstrap):
    """Yield index sequence under moving, circular, or Politis-Romano stationary bootstrap."""
    if bootstrap == "circular":
        i = int(rng.integers(0, n))
        return [(i + k) % n for k in range(block)]
    if bootstrap == "stationary":
        # True Politis-Romano stationary bootstrap: each contiguous circular
        # block has geometric length L ~ Geom(1 / block) with exact mean `block`.
        p = 1.0 / max(block, 1)
        length = int(rng.geometric(p))
        i = int(rng.integers(0, n))
        return [(i + k) % n for k in range(length)]
    # Moving block bootstrap (legacy default when SimpleNamespace omits `bootstrap`).
    i = int(rng.integers(0, max(1, n - block + 1)))
    return list(range(i, min(i + block, n)))


def run_step(target, returns, rng, a, total=None, acct=None, intraday=None,
             intraday_eq=None):
    """-> (outcome, days) for one challenge step, guard and consistency bar applied.

    `acct`, when given, accumulates the account-level path statistics; it is fed
    the SAME post-guard return the step books, so the two can never disagree.
    `intraday`, when given, holds each bar's intraday low relative to `day_base`
    (for the daily guard and daily wall). `intraday_eq`, when given, holds each
    bar's intraday low relative to `pre_equity` (for total underwater DD); when
    omitted alongside `intraday`, falls back to `intraday`.
    """
    n, equity, days, best = len(returns), 1.0, 0, 0.0
    caught_at = a.halt - a.slip
    flat_left = 0
    bootstrap = getattr(a, "bootstrap", "moving")
    shock_p = float(getattr(a, "tail_shock_prob", 0.0) or 0.0)
    shock_mult = float(getattr(a, "tail_shock_mult", 1.5) or 1.5)
    worst_obs = float(np.min(returns)) if n else 0.0
    if intraday is not None and len(intraday):
        worst_obs = min(worst_obs, float(np.min(intraday)))
    if intraday_eq is not None and len(intraday_eq):
        worst_obs = min(worst_obs, float(np.min(intraday_eq)))
    shock_ret = max(-0.99, min(0.0, worst_obs) * shock_mult)
    while days < a.max_days:
        for idx in _sample_indices(n, a.block, rng, bootstrap):
            x = float(returns[idx])
            lo_daily = float(intraday[idx]) if intraday is not None else x
            lo_eq = (float(intraday_eq[idx]) if intraday_eq is not None
                     else (lo_daily if intraday is not None else x))
            days += 1
            eps = 1e-9
            if flat_left > 0:
                flat_left -= 1
                x = 0.0
                lo_daily = 0.0
                lo_eq = 0.0
            elif shock_p > 0.0 and rng.random() < shock_p:
                # Parametric tail/gap shock: bypasses the sampled guard to stress
                # unseen tail events beyond the empirical historical worst day.
                x = shock_ret
                lo_daily = shock_ret
                lo_eq = shock_ret
            # The guard fires BEFORE the day is booked whenever the loss reaches
            # the halt line (a.halt), not only past caught_at: a day in
            # [caught_at, a.halt] still triggers the breaker, pays slippage, and
            # enters the post-halt flat window.
            elif a.mode != "none" and lo_daily <= a.halt + eps:
                # Convert day_base-relative halt return to pre_equity-relative
                # return via base_ratio = day_base / pre_equity = (1+lo_eq)/(1+lo_daily)
                # so overnight floating-loss overhangs are not double-counted.
                base_ratio = (max(1.0, (1.0 + lo_eq) / max(1.0 + lo_daily, 1e-9))
                              if lo_daily != lo_eq else 1.0)
                if a.mode == "perfect":
                    x = min(0.0, base_ratio * (1.0 + a.halt) - 1.0)
                    lo_daily = min(a.halt, (1.0 + x) / base_ratio - 1.0)
                    lo_eq = x
                    flat_left = getattr(a, "post_halt_flat", 1)
                elif a.mode == "slipped" or rng.random() >= a.p_miss:
                    x = min(-a.slip, base_ratio * (1.0 + caught_at) - 1.0)
                    lo_daily = min(caught_at, (1.0 + x) / base_ratio - 1.0)
                    lo_eq = x
                    flat_left = getattr(a, "post_halt_flat", 1)
            prev = equity
            prev_acct_eq = acct.equity if acct is not None else None
            prev_acct_peak = acct.peak if acct is not None else None
            equity *= 1 + x
            if acct is not None:
                acct.book(x)
            best = max(best, equity - prev)
            if lo_daily <= a.daily + eps:
                return "daily", days
            # EPS, matching fix_runner.halt_decision/prop_guard: the thresholds are
            # products of decimals with no exact binary form (1.1 * 0.9 =
            # 0.9900000000000001), so an exact -10.00% day compared strictly and
            # did NOT breach. Round toward halting.
            if a.total_mode == "underwater":
                if acct is None:
                    raise ValueError("total_mode='underwater' requires an _Acct instance")
                # Check both intraday floating low (relative to pre_equity, never
                # day_base) against prior peak, and EOD equity against running peak.
                acct_low = min(acct.equity, prev_acct_eq * (1.0 + lo_eq))
                if acct_low - (1.0 + a.total) * prev_acct_peak <= eps:
                    return "total", days
                if acct.equity - (1.0 + a.total) * acct.peak <= eps:
                    return "total", days
            else:
                eq_low = min(equity, prev * (1.0 + lo_eq))
                if eq_low - 1 <= (a.total if total is None else total) + eps:
                    return "total", days
            if equity - 1 >= max(target, best / a.consistency):
                return "pass", days
            if days >= a.max_days:
                break
    return "timeout", days


def run(label, returns, a, intraday=None, intraday_eq=None):
    fast = None
    if _mc_guarded_fast is not None:
        fast = _mc_guarded_fast(
            returns=returns,
            targets=a.targets,
            paths=a.paths,
            block=a.block,
            bootstrap=getattr(a, "bootstrap", "moving"),
            total_mode=a.total_mode,
            guard_mode=a.mode,
            halt=a.halt,
            slip=a.slip,
            p_miss=a.p_miss,
            post_halt_flat=getattr(a, "post_halt_flat", 1),
            daily=a.daily,
            total=a.total,
            consistency=a.consistency,
            max_days=a.max_days,
            shock_p=float(getattr(a, "tail_shock_prob", 0.0) or 0.0),
            shock_mult=float(getattr(a, "tail_shock_mult", 1.5) or 1.5),
            seed=a.seed,
            intraday=intraday,
            intraday_eq=intraday_eq,
        )

    if fast is not None:
        res = fast["counts"]
        days = fast["pass_days"]
        dds = fast["dds"]
        lows = fast["lows"]
        pfs = fast["pfs"]
    else:
        rng = np.random.default_rng(a.seed)
        res = {"pass": 0, "daily": 0, "total": 0, "timeout": 0}
        days, dds, pfs, lows = [], [], [], []
        for _ in range(a.paths):
            total_days, alive = 0, True
            acct = _Acct()
            bal = 1.0
            for target in a.targets:
                floor = None
                if a.total_mode == "static":
                    floor = (1.0 + a.total) / bal - 1.0
                outcome, d = run_step(target, returns, rng, a, total=floor, acct=acct,
                                      intraday=intraday, intraday_eq=intraday_eq)
                total_days += d
                if outcome != "pass":
                    res[outcome] += 1
                    alive = False
                    break
                bal *= 1.0 + target
            if alive:
                res["pass"] += 1
                days.append(total_days)
            dds.append(acct.max_dd)
            lows.append(acct.low - 1.0)
            if np.isfinite(acct.profit_factor):
                pfs.append(acct.profit_factor)
    pr = res["pass"] / a.paths
    se = 100.0 * np.sqrt(pr * (1.0 - pr) / max(a.paths, 1))
    q = np.percentile(days, [50, 75, 95]) if len(days) else [-1, -1, -1]
    print(f"  {label:>8s} | pass {100*pr:6.2f}%±{se:4.2f}  "
          f"DQ-daily {100*res['daily']/a.paths:5.2f}%  "
          f"DQ-total {100*res['total']/a.paths:5.2f}%  "
          f"timeout {100*res['timeout']/a.paths:5.2f}%  "
          f"| days med {q[0]:4.0f}  p75 {q[1]:4.0f}  p95 {q[2]:4.0f}")
    if not getattr(a, "risk_stats", False):
        return
    dd, low, pf = 100 * np.asarray(dds), 100 * np.asarray(lows), np.asarray(pfs)
    print(f"  {'':>8s} | maxDD  med {np.percentile(dd,50):6.2f}%  "
          f"p95 {np.percentile(dd,5):6.2f}%  p99 {np.percentile(dd,1):6.2f}%  "
          f"WORST {dd.min():6.2f}%   "
          + ("(underwater from peak; THIS is the rule)"
             if a.total_mode == "underwater" else "(peak-to-trough; does NOT disqualify)"))
    if a.total_mode != "underwater":
        print(f"  {'':>8s} | low vs INITIAL  med {np.percentile(low,50):6.2f}%  "
              f"p99 {np.percentile(low,1):6.2f}%  WORST {low.min():6.2f}%   "
              # `low` is in PERCENT here, a.total is a FRACTION — scale or this reads
              # 80%+ instead of a fraction of a percent.
              f"-> touched the static line: {100*(low <= 100*a.total).mean():.2f}%")
    print(f"  {'':>8s} | profit factor  med {np.percentile(pf,50):5.2f}  "
          f"p5 {np.percentile(pf,5):5.2f}  p95 {np.percentile(pf,95):5.2f}  "
          f"MAX {pf.max():5.2f}")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--curve", action="append", required=True, metavar="LABEL=CSV",
                   help="repeatable; CSV from oanda_book_simulator.py --venue ctrader")
    p.add_argument("--mode", choices=MODES, default=None,
                   help="omit to sweep every model, which is the useful default")
    p.add_argument("--halt", type=float, default=-0.024,
                   help="PROP_DAILY_DD_LIMIT * PROP_HALT_FRACTION (default 3%% * 0.80)")
    p.add_argument("--slip", type=float, default=0.004,
                   help="lag + serial close + spread, as a fraction (default 0.4pp)")
    p.add_argument("--post-halt-flat", type=int, default=1, metavar="K",
                   help="days booked flat after the breaker fires. Default 1 = "
                        "live no-reopen-next-day state; 0 = old reopen-next-day "
                        "model; K>1 prices a fixed surrender window")
    p.add_argument("--p-miss", type=float, default=0.10,
                   help="probability the guard does nothing, for --mode leaky")
    p.add_argument("--daily", type=float, default=-0.03)
    p.add_argument("--total", type=float, default=-0.10,
                   help="the account max-loss line. underwater: a fraction of the "
                        "RUNNING PEAK (equity <= 0.9 * peak); static/step: of the "
                        "initial balance")
    p.add_argument("--total-mode", choices=("underwater", "static", "step"),
                   default="underwater",
                   help="underwater = 10%% off the running peak, which trails up "
                        "with profit (the real rule); static = one fixed line below "
                        "the initial balance (superseded, was default to "
                        "2026-11-24); step = re-based each step (superseded)")
    p.add_argument("--consistency", type=float, default=0.50,
                   help="lower it to stress the gross-winners numerator")
    p.add_argument("--risk-stats", action="store_true",
                   help="also report per-path max drawdown, low-water mark against "
                        "the INITIAL balance, and profit factor. The two drawdowns "
                        "are different rules: peak-to-trough does NOT disqualify, "
                        "the static low-water line does")
    p.add_argument("--targets", default="0.10,0.05")
    p.add_argument("--paths", type=int, default=20000)
    p.add_argument("--block", type=int, default=60)
    p.add_argument("--bootstrap", choices=("circular", "stationary", "moving"),
                   default="circular",
                   help="block resampling scheme (default circular eliminates edge bias)")
    p.add_argument("--intraday", choices=("close", "cotimed", "worst1"),
                   default="close",
                   help="use risk_model_sim intraday_low_* columns jointly with close returns")
    p.add_argument("--tail-shock-prob", type=float, default=0.0,
                   help="daily probability of an uncatchable gap shock beyond observed worst")
    p.add_argument("--tail-shock-mult", type=float, default=1.5,
                   help="multiple of historical worst day for injected tail shocks")
    p.add_argument("--max-days", type=int, default=2000)
    p.add_argument("--seed", type=int, default=7)
    a = p.parse_args()

    a.targets = [float(t) for t in a.targets.split(",")]
    curves = {}
    intraday_map = {}
    intraday_eq_map = {}
    for spec in a.curve:
        if "=" not in spec:
            raise SystemExit(f"--curve wants LABEL=CSV, got {spec!r}")
        label, path = spec.split("=", 1)
        loaded = load(path, intraday=a.intraday)
        if a.intraday == "close":
            curves[label] = loaded
            intraday_map[label] = None
            intraday_eq_map[label] = None
        else:
            curves[label], intraday_map[label], intraday_eq_map[label] = loaded

    print(f"rules       daily {a.daily:.1%}  total {a.total:.1%} ({a.total_mode})  "
          f"consistency {a.consistency:.0%}  targets {a.targets}")
    print(f"guard       halt {a.halt:.2%}  slip {a.slip:.2%}  p_miss {a.p_miss:.0%}"
          f"  post-halt flat {a.post_halt_flat}d  intraday {a.intraday}")
    print(f"paths       {a.paths}  block {a.block} ({a.bootstrap})"
          + (f"  tail-shock p={a.tail_shock_prob:g} x{a.tail_shock_mult:g}"
             if a.tail_shock_prob > 0 else ""))
    for label, r in curves.items():
        lo = intraday_map[label]
        extra = f", worst intra {lo.min()*100:.2f}%" if lo is not None else ""
        print(f"input       {label}: {len(r)} daily returns, worst close {r.min()*100:.2f}%{extra}")

    for mode in ([a.mode] if a.mode else MODES):
        a.mode = mode
        tag = f"{mode} (p_miss {a.p_miss:.0%})" if mode == "leaky" else mode
        print(f"\n--- guard: {tag} ---")
        for label, r in curves.items():
            run(label, r, a, intraday=intraday_map[label],
                intraday_eq=intraday_eq_map[label])

    if a.mode != "none":
        print("\n  NOTE truncation only ever HELPS here. The real breaker also fires on\n"
              "  days that dip past the halt intraday and would have closed green,\n"
              "  locking the loss and paying a full set of re-entries. Not modelled —\n"
              "  every guarded figure above is better than reality.")


if __name__ == "__main__":
    main()
