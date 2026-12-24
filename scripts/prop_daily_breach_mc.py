"""DIAGNOSTIC ONLY — Prop-challenge DAILY-DD breach correlation sensitivity.

WARNING: Do NOT use this script for position sizing. It reconstructs the book as
`raw_return * portfolio_weight`, which understates real risk-budgeted cTrader
sizing by ~8x (see `.claude/skills/sleeve-ops/references/montecarlo.md`).
For real prop sizing decisions, use `scripts/risk_model_sim.py` +
`scripts/prop_guarded_mc.py` / `scripts/prop_ruin_mc.py`.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np, pandas as pd
import portfolio as P

# 2020-08-01 ensures ETH_USD (first bar 2020-01-02) has warmup before scoring.
START = '2020-08-01'
SCALES = [1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0]
N_SIM = 50000
BLOCKS = [1, 5, 10, 20]
HORIZONS = [60, 252, 504, 756]
SEED = 777
DAILY = -0.03


def sample_block(arr, rng, n, block):
    if block <= 1:
        return rng.choice(arr, size=n, replace=True)
    chunks = []
    total = 0
    while total < n:
        st = rng.integers(0, max(1, len(arr) - block + 1))
        c = arr[st:st + block]
        chunks.append(c)
        total += len(c)
    return np.concatenate(chunks)[:n]


def main():
    print("WARNING: DIAGNOSTIC ONLY — raw_return x weight understates live sizing ~8x. "
          "Do NOT quote `scale` for sizing; use risk_model_sim.py + prop_guarded_mc.py.",
          file=sys.stderr)
    end = pd.Timestamp.now("UTC").strftime('%Y-%m-%d')
    strategies = P.load_strategies(0.0)
    inst_map = {r['id']: r.get('instrument') for r in strategies if r.get('instrument')}
    rets = {}
    sigs = {}
    wf = {r['id']: r['walk_forward_gt_score'] for r in strategies}
    for r in strategies:
        # Fetch from P.DEFAULT_START so indicators warm up before START scoring window.
        built = P.build_strategy_returns(r, P.DEFAULT_START, end)
        if built:
            rets[r['id']], sigs[r['id']] = built
    weights, vols, decay = P.inverse_vol_weights(rets, sigs, wf)
    corr = P.compute_correlation_matrix(rets)
    cond_corr = P.compute_conditional_correlation_matrix(rets, signals_dict=sigs)
    flags = P.flag_correlated_pairs(corr, wf, cond_corr=cond_corr)
    for sid in {w for *_, w in flags}:
        if sid in weights:
            weights[sid] *= 0.5
    s = sum(weights.values())
    if s:
        weights = {k: v / s for k, v in weights.items()}
    weights = P._apply_cluster_caps(weights, instruments=inst_map)

    daily = None
    for sid, r in rets.items():
        x = r * weights.get(sid, 0) * P.scheduled_decay_scale(r, sigs[sid], wf.get(sid, 0.0)) * P.kelly_scale(r)
        daily = x if daily is None else daily.add(x, fill_value=0)
    daily = daily.fillna(0).loc[pd.Timestamp(START):pd.Timestamp(end)]
    arr = daily.values.astype(float)
    arr = arr[np.isfinite(arr)]

    print('base_worst_pct', round(arr.min() * 100, 3), 'days', len(arr))
    print('scale horizon block breach_pct p1_worst_day_pct p01_worst_day_pct median_worst_day_pct')

    for horizon in HORIZONS:
        for block in BLOCKS:
            rng = np.random.default_rng(SEED + horizon * 100 + block)
            base = np.empty((N_SIM, horizon), dtype=float)
            for i in range(N_SIM):
                base[i] = sample_block(arr, rng, horizon, block)
            for scale in SCALES:
                worst = (base * scale).min(axis=1)
                print(scale, horizon, block,
                      round((worst <= DAILY).mean() * 100, 3),
                      round(np.quantile(worst, 0.01) * 100, 3),
                      round(np.quantile(worst, 0.001) * 100, 3),
                      round(np.median(worst) * 100, 3))


if __name__ == '__main__':
    main()
