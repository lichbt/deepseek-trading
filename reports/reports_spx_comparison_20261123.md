# SPX500_USD sleeve comparison — backtest + prop MC

Window for "solo" columns: 2020-08-02 → 2026-11-23, `--risk 0.005`, `--max-risk 0.02`, `--venue ctrader`,
full carry policy. Each sleeve simulated ALONE at weight 1.0 (heat 0.5%), then 20k-path two-step MC.
**MC pass% is timeout-dominated at 0.5% heat** — one sleeve cannot reach +10% inside the horizon, so read the
median-end columns and the risk columns, not pass%.

| sleeve | status | WF/HO | torture | 12y ret % | 12y SR | 12y maxDD % | 2020+ SR | 2024+ SR | solo 2020+ ret % | solo SR | solo maxDD % | solo worst day % | MC pass % | MC total DQ % | MC med 120d % | MC med 252d % |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `spx500usd_auto_20261122_160237_i25` | paper_trading | 0.664/1.182 | [] | +136.7 | 0.84 | -21.6 | 0.72 | 0.98 | +6.78 | 0.658 | -2.53 | -0.56 | 2.31 | 0.00 | 0.38 | 0.91 |
| `spx500usd_auto_20260817_190519_i1` | paper_trading | 0.665/1.275 | [] | +66.8 | 0.73 | -13.4 | 0.53 | 1.65 | +2.59 | 0.462 | -1.71 | -0.55 | 0.00 | 0.00 | 0.21 | 0.42 |
| `spx500usd_auto_20260831_183546_i28` | retired | 0.813/0.857 | [] | +123.9 | 0.83 | -8.6 | 0.60 | 0.63 | -0.03 | 0.005 | -3.14 | -0.76 | 0.07 | 0.03 | 0.02 | 0.06 |
| `spx500usd_auto_20260919_205856_i24` | passed_but_fragile | 0.729/0.685 | ["signal_shuffle"] | +143.6 | 0.68 | -16.0 | 0.80 | 0.77 | +0.94 | 0.128 | -2.43 | -0.57 | 0.00 | 0.00 | 0.07 | 0.11 |
| `spx500usd_auto_20260915_220226_i18` | passed | 0.503/**0.496** | [] | +174.8 | 0.67 | -20.4 | **0.40** | **0.43** | -0.22 | **-0.021** | -4.07 | -0.54 | 0.00 | 0.01 | -0.03 | -0.08 |

## Answer to the question

`spx500usd_auto_20260915_220226_i18` is **not** better than `i28`. It has the higher 12-year total (+174.8% vs +123.9%),
but worse on every risk axis: SR 0.67 vs **0.83**, maxDD -20.4% vs **-8.6%**, 2020+ SR **0.40** vs 0.60, 2024+ SR **0.43** vs 0.63,
and it is the only SPX sleeve whose standalone 2020+ backtest is **negative** (-0.22%, SR -0.02, median MC end -0.08%).
Its own validator agrees in direction: HO 0.496 is the weakest of the four (the gate only requires HO > 0, so it still passes), and WF 0.503 is the lowest WF.
