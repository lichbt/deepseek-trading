#!/usr/bin/env python3
"""Risk of ruin measured the way the firm measures it — on the INTRADAY low.

WHY THIS EXISTS. Every other Monte Carlo in this repo (prop_realsim_mc,
prop_twostep_mc, prop_guarded_mc) bootstraps CLOSE-TO-CLOSE daily returns and
tests the prop limits against them. The firm does not. It breaches "if your
equity drops below your calculated daily threshold AT ANY POINT during the day",
which means a day that dips to -3.2% and closes at -1.1% is a DEAD ACCOUNT that
every close-to-close model scores as a mild loss.

So this resamples the PAIR (close_return, intraday_return) per day, keeping them
together so their relationship survives the bootstrap, and tests:

  daily breach   intraday_return <= -daily_limit          (floating low, not close)
  total breach   equity path low <= step_start * (1-total_limit)
  guard          intraday_return <= -daily_limit*fraction -> day ends at the halt
                 level plus slippage, UNLESS the guard misses (p_miss)

THE INTRADAY SERIES IS A BOUND, NOT A PATH. risk_model_sim emits two:
`intraday_low_cotimed` assumes every open sleeve hits its worst tick at the same
moment (conservative, over-reports breaches) and `intraday_low_worst1` assumes
only the single worst sleeve dips (optimistic). The truth is between them, so
this reports BOTH and the honest answer is the range. Quoting either alone is
the same class of error this script exists to correct.

STILL TRUE, AND UNFIXABLE HERE: a block bootstrap cannot produce a day worse than
the worst that occurred. These are conditional on the observed tail being
representative, and the observed tail rests on ONE day (2024-06-06).
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent)); sys.path.insert(0, str(HERE))


def _sample_indices(n, block, rng, bootstrap):
    if bootstrap == "circular":
        i = int(rng.integers(0, n))
        return [(i + k) % n for k in range(block)]
    if bootstrap == "stationary":
        # True Politis-Romano stationary bootstrap: geometric block length with mean `block`.
        p = 1.0 / max(block, 1)
        length = int(rng.geometric(p))
        i = int(rng.integers(0, n))
        return [(i + k) % n for k in range(length)]
    i = int(rng.integers(0, max(1, n - block + 1)))
    return list(range(i, min(i + block, n)))


def run_paths(close, intra, rng, targets, daily, total, halt_frac, slip,
              p_miss, guard, block, paths, max_days, consistency=0.50,
              bootstrap="circular", tail_shock_prob=0.0, tail_shock_mult=1.5,
              intra_eq=None):
    """-> dict of outcome shares and day quantiles. Ruin = daily OR total breach.

    `close`: true 1-day close-to-close return (`pnl / pre_equity`) for compounding.
    `intra`: intraday low relative to `day_base` (`max(balance, pre_equity)`),
             used for the daily guard trigger and daily loss wall.
    `intra_eq`: optional intraday low relative to `pre_equity`, used for the
                underwater total-DD check (defaults to `intra` when omitted).
    """
    n = len(close)
    halt_level = -abs(daily) * halt_frac
    caught_at = halt_level - slip
    worst_intra = float(np.min(intra)) if n else 0.0
    if intra_eq is not None and len(intra_eq):
        worst_intra = min(worst_intra, float(np.min(intra_eq)))
    shock_ret = max(-0.99, min(0.0, worst_intra) * tail_shock_mult)
    out = {"pass": 0, "ruin_daily": 0, "ruin_total": 0, "timeout": 0}
    ok_days, fail_days = [], []

    for _ in range(paths):
        total_days, alive, failed = 0, True, None
        acct, acct_peak = 1.0, 1.0     # account equity and EOD high-water mark
        for target in targets:
            equity, days, best = 1.0, 0, 0.0
            while days < max_days and alive:
                for j in _sample_indices(n, block, rng, bootstrap):
                    days += 1
                    c = float(close[j])
                    lo_daily = float(intra[j])
                    lo_eq = float(intra_eq[j]) if intra_eq is not None else lo_daily
                    if tail_shock_prob > 0.0 and rng.random() < tail_shock_prob:
                        # Uncatchable tail/gap shock beyond the observed worst day.
                        c = shock_ret
                        lo_daily = shock_ret
                        lo_eq = shock_ret
                    elif guard and lo_daily <= halt_level + 1e-9:
                        # Guard sees the floating low cross the line. Convert
                        # day_base-relative caught_at into pre_equity-relative
                        # return via base_ratio = day_base / pre_equity.
                        if not (p_miss and rng.random() < p_miss):
                            base_ratio = (max(1.0, (1.0 + lo_eq) / max(1.0 + lo_daily, 1e-9))
                                          if lo_daily != lo_eq else 1.0)
                            c = min(-slip, base_ratio * (1.0 + caught_at) - 1.0)
                            lo_daily = min(caught_at, (1.0 + c) / base_ratio - 1.0)
                            lo_eq = c
                    # Always test the resulting low against the daily wall — even
                    # after a caught halt, because halt_level - slip can itself
                    # cross -daily_limit (e.g. halt_frac=0.90 + 0.4pp slip).
                    if lo_daily <= -abs(daily) + 1e-9:
                        failed, alive = "ruin_daily", False
                        break
                    prev = equity
                    equity = equity * (1 + c)
                    best = max(best, equity - prev)
                    # UNDERWATER: 10% off the ACCOUNT high-water mark, which
                    # carries across steps. Judge intraday low relative to pre_equity
                    # (lo_eq), not day_base, so overnight overhangs are not double-counted.
                    acct_low = acct * (1 + lo_eq)
                    acct = acct * (1 + c)
                    if min(acct_low, acct) <= (1 - abs(total)) * acct_peak + 1e-9:
                        failed, alive = "ruin_total", False
                        break
                    acct_peak = max(acct_peak, acct)
                    if equity - 1 >= max(target, best / consistency):
                        break
                    if days >= max_days:
                        break
                if not alive:
                    break
                if equity - 1 >= max(target, best / consistency):
                    break
                if days >= max_days:
                    break
            total_days += days
            if not alive:
                break
            if equity - 1 < max(target, best / consistency):
                failed, alive = "timeout", False
                break
        if alive:
            out["pass"] += 1
            ok_days.append(total_days)
        else:
            out[failed] += 1
            fail_days.append(total_days)

    pr = out["pass"] / paths
    ruin_p = (out["ruin_daily"] + out["ruin_total"]) / paths
    q = np.percentile(ok_days, [50, 75]) if ok_days else [np.nan, np.nan]
    mok = float(np.mean(ok_days)) if ok_days else float("nan")
    mdf = float(np.mean(fail_days)) if fail_days else 0.0
    return {
        "pass_pct": 100 * pr,
        "pass_se_pct": 100 * np.sqrt(pr * (1 - pr) / max(paths, 1)),
        "ruin_pct": 100 * ruin_p,
        "ruin_se_pct": 100 * np.sqrt(ruin_p * (1 - ruin_p) / max(paths, 1)),
        "ruin_daily_pct": 100 * out["ruin_daily"] / paths,
        "ruin_total_pct": 100 * out["ruin_total"] / paths,
        "timeout_pct": 100 * out["timeout"] / paths,
        "median_days": q[0], "p75_days": q[1],
        "expected_days_per_funded": (mok + (1 - pr) / pr * mdf) if pr else float("inf"),
    }


def series_from(df, initial=100000.0):
    """Return `(close, cot_daily, w1_daily, cot_eq, w1_eq)` per bar.

    - `close`: true 1-day close-to-close return (`pnl / pre_equity`) so carried
      floating losses are NEVER double-counted when compounding across days.
    - `cot_daily`, `w1_daily`: intraday low relative to `day_base = max(balance, pre_equity)`
      for the daily guard and daily loss wall.
    - `cot_eq`, `w1_eq`: intraday low relative to `pre_equity` for the underwater
      total-DD check.
    """
    eq = df.equity.values.astype(float)
    pre_eq = eq - df.pnl.values.astype(float)
    base = df.day_base.values.astype(float)
    close = df.pnl.values.astype(float) / pre_eq
    cot_daily = np.minimum(df.intraday_low_cotimed.values / base - 1.0, eq / base - 1.0)
    w1_daily = np.minimum(df.intraday_low_worst1.values / base - 1.0, eq / base - 1.0)
    cot_eq = np.minimum(df.intraday_low_cotimed.values / pre_eq - 1.0, close)
    w1_eq = np.minimum(df.intraday_low_worst1.values / pre_eq - 1.0, close)
    return close, cot_daily, w1_daily, cot_eq, w1_eq


def main():
    import risk_model_sim as RS
    import portfolio as P
    import pickle

    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", type=float, nargs="+", default=[1.0, 1.15, 1.30, 1.60])
    ap.add_argument("--paths", type=int, default=20000)
    ap.add_argument("--block", type=int, default=60)
    ap.add_argument("--bootstrap", choices=("circular", "stationary", "moving"),
                    default="circular")
    ap.add_argument("--tail-shock-prob", type=float, default=0.0)
    ap.add_argument("--tail-shock-mult", type=float, default=1.5)
    ap.add_argument("--p-miss", type=float, nargs="+", default=[0.0, 0.25])
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    blob = Path(RS.DEFAULT_SLEEVES).read_bytes()
    loaded_sleeves = pickle.loads(blob)
    sids = [s.sid for s in loaded_sleeves]
    inst_map = {s.sid: s.instrument for s in loaded_sleeves}
    n = len(sids)

    def capped(k):
        old = P.CLUSTER_CAP
        try:
            P.CLUSTER_CAP = 3.0
            w = P._apply_cluster_caps({s: 1.0 / n for s in sids}, instruments=inst_map)
        finally:
            P.CLUSTER_CAP = old
        return {s: v * n * k for s, v in w.items()}

    cfg = RS.config_from(0.005, 0.02, 0.80, ())
    print("RISK OF RUIN on the INTRADAY low (block=%d, %s, paths=%d, targets 10%%+5%%)"
          % (a.block, a.bootstrap, a.paths))
    if a.tail_shock_prob > 0:
        print("tail shock overlay: p=%g, mult=%gx observed worst"
              % (a.tail_shock_prob, a.tail_shock_mult))
    print("cotimed = conservative bound (all sleeves worst-tick together)")
    print("worst1  = optimistic bound (only the worst sleeve dips)\n")
    print("%5s %8s | %-32s | %-32s"
          % ("ws", "measure", "NO GUARD", "GUARD (p_miss shown)"))
    print("%5s %8s | %14s %8s %8s | %14s %8s %8s"
          % ("", "", "ruin%±SE", "median", "E[d/f]", "ruin%±SE", "median", "E[d/f]"))
    for k in a.ws:
        df, s = RS.run(cfg, blob, guard=False, weight_scale_override=capped(k))
        close, cot_d, w1_d, cot_e, w1_e = series_from(df)
        for label, lo_d, lo_e in (("cotimed", cot_d, cot_e), ("worst1", w1_d, w1_e)):
            rng = np.random.default_rng(a.seed)
            ng = run_paths(close, lo_d, rng, (0.10, 0.05), 0.03, 0.10, 0.80,
                           0.004, 0.0, False, a.block, a.paths, 2000,
                           bootstrap=a.bootstrap,
                           tail_shock_prob=a.tail_shock_prob,
                           tail_shock_mult=a.tail_shock_mult,
                           intra_eq=lo_e)
            row = "%5.2f %8s | %7.2f±%-5.2f %8.0f %8.0f" % (
                k, label, ng["ruin_pct"], ng["ruin_se_pct"],
                ng["median_days"], ng["expected_days_per_funded"])
            for pm in a.p_miss:
                rng = np.random.default_rng(a.seed)
                g = run_paths(close, lo_d, rng, (0.10, 0.05), 0.03, 0.10, 0.80,
                              0.004, pm, True, a.block, a.paths, 2000,
                              bootstrap=a.bootstrap,
                              tail_shock_prob=a.tail_shock_prob,
                              tail_shock_mult=a.tail_shock_mult,
                              intra_eq=lo_e)
                row += " | %7.2f±%-5.2f %8.0f %8.0f" % (
                    g["ruin_pct"], g["ruin_se_pct"],
                    g["median_days"], g["expected_days_per_funded"])
            print(row, flush=True)
    print("\np_miss columns: %s" % ", ".join("%.0f%%" % (100 * p) for p in a.p_miss))
    print("A block bootstrap CANNOT produce a day worse than the observed worst,")
    print("and the observed worst rests on ONE day. These are conditional numbers.")


if __name__ == "__main__":
    main()
