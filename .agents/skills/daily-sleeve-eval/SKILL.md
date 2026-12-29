---
name: daily-sleeve-eval
description: >-
  Evaluate yesterday's newly passed candidate sleeves from overnight auto-research
  against the live ds81 prop book: runs the 6-check evaluate lens, live-book
  correlation check (same-instrument incumbents + whole-book both-in-market), and
  real-sized cTrader book simulation + two-step underwater Monte Carlo to decide
  ADD, SWAP, or REJECT for each sleeve. Use for daily morning triage (7:15 AM
  scheduled run) or whenever asked to evaluate yesterday's / recent passed sleeves.
---

# daily-sleeve-eval

Read-only daily evaluation pipeline for newly passed candidate sleeves (`passed` /
`passed_but_fragile`) against the live prop book on `ds81`.

Produces an actionable **ADD / SWAP / REJECT** decision table — **never deploys,
retires, or mutates `pipeline.db` or `ds81`**. Any actual deploy/retire requires
explicit user confirmation naming the sleeve and runs through
`.claude/skills/sleeve-ops/references/deploy.md`.

## Procedure

### 1. Run the unified evaluation + correlation + MC script

Run from the main repo checkout that owns `pipeline.db` and `venv`
(typically `/home/lichbt/deepseek-oanda-trading`):

```bash
./venv/bin/python .agents/skills/daily-sleeve-eval/scripts/daily_eval.py \
    --out-json /tmp/daily_sleeve_eval.json
```

Useful flags for ad-hoc / manual invocations:
- `--date YYYY-MM-DD` — evaluate a specific UTC date (default: yesterday UTC,
  which matches the full prior day when scheduled at 07:15 AM +07:00 = 00:15 UTC).
- `--since-hours 24` — rolling 24h window instead of UTC calendar day.
- `--sids sid1,sid2` — evaluate explicit candidate IDs.
- `--force-mc` — run book sim + MC even for candidates flagged REJECT pre-MC.
- `--skip-mc` — evaluation + correlation check only.
- `--local-snapshot` — skip SSH to `ds81` and use `reports/book_snapshot.db` +
  `reports/book_state.json`.

> **Why this script exists (do not bypass with bare `evaluate_strategy.py`):**
> The local research `pipeline.db` has **0 `paper_trading` rows** (live sleeves
> live on `ds81:/srv/ctrader/data/pipeline.db`). Running `evaluate_strategy.py`
> bare against local `pipeline.db` sees an empty live book and misses every
> incumbent and correlation check. `daily_eval.py` syncs a read-only copy of the
> live book + `/srv/ctrader/env` knobs from `ds81` into a temp merged DB, then
> runs the repo's exact `evaluate_strategy`, `risk_model_sim`, and
> `prop_guarded_mc` engines.

### 2. Verify every check & flag before issuing verdicts

Review the output of `daily_eval.py` against `.claude/skills/sleeve-ops/references/evaluate.md`
and `references/montecarlo.md`:

1. **Tradeability** — instrument must be `routable` in `ctrader_symbols.json`
   (not `unroutable`, `absent`, or `unmapped_but_available`).
2. **Reconstruction sanity** — verify no all-zero return artifact, no stale
   supplementary feed (`FRESHNESS=OK`), `LOOKAHEAD=PASS` (flip ≤ 5%), and
   `ENTRYOP` not `DEFECT`.
   - If a surviving candidate has **Sharpe > 3.0** or suspiciously smooth returns,
     inspect its code and run a manual causal replay before recommending ADD/SWAP.
3. **Directionality, L/S split & concentration** — reject net-long beta on equity
   indices/crypto with a dead short leg, and reject top-2-year concentration > 60–65%.
4. **Recent decay** — reject `RECENT30 DECAYED` sleeves.
5. **Correlation vs live ds81 book** — read **`both-in-mkt` correlation** and
   **`same-dir` %**, not diluted full-sample correlation:
   - `|both-in-mkt| < 0.30`: uncorrelated / genuine diversifier.
   - `|both-in-mkt| >= 0.30` or `same-dir >= 70%` against a same-instrument live
     incumbent: overlapping — only viable as a **SWAP** if it dominates the incumbent.
6. **Real-sized cTrader Book Sim & Two-Step Underwater MC** (both `2020-08-01`
   multi-regime and `2024-01-01` OOS windows, `--venue ctrader`, live `EFF_RISK`,
   live carry policy, `--total-mode underwater --bootstrap stationary --intraday cotimed`):
   - Compare each arm (`ADD_*`, `SWAP_*`, `COMBO`) against `LIVE_BASE` on:
     - 2-step Pass% (±SE)
     - Daily DQ% and Total Underwater DQ%
     - Worst day (close AND intraday cotimed) vs the -3.00% wall / -2.40% halt
     - Book Sharpe, MaxDD, median/p95 days to funded, and deployed risk delta.
   - Always note the bootstrap caveat: 0.00% daily DQ means no resampled historical
     day breached the wall, not that breach is impossible.

### 3. Decision matrix (`ADD` / `SWAP` / `REJECT`)

| Verdict | Criteria |
|---|---|
| **ADD** | Routable, passes all 6 checks, uncorrelated (`max \|both-in-mkt\| < 0.30`), AND improves (or holds neutral on) MC pass% & Sharpe across both windows without widening worst-day intraday DD or increasing underwater DQ. |
| **SWAP** (`<incumbent>` → `<candidate>`) | Routable, passes all 6 checks, dominates a correlated live incumbent on Sharpe/DD/decay, AND the SWAP arm beats `LIVE_BASE` on MC pass%/Sharpe/DD without worsening worst day. |
| **REJECT** | Unroutable, fails any hard gate (look-ahead, stale feed, entry-op defect, decayed, beta/concentration), dominated by live incumbents, OR degrades MC pass% / widens worst day / raises underwater DQ. |

### 4. Report format (for the new thread)

If 0 candidates passed yesterday, report a 2-line confirmation with the UTC date
and live book summary.

Otherwise, post a concise markdown report with:
1. **Header**: UTC date evaluated, live `ds81` book snapshot (`N` sleeves,
   `BASE_RISK × BOOK_SCALE = EFF_RISK`, `CLUSTER_CAP`, carry policy).
2. **Verdict Summary Table**: `sleeve | instrument | status | tradeable | recon SR / maxDD / decay | max |both-in-mkt| | Verdict (ADD / SWAP / REJECT) | key reason`.
3. **Evaluation & Correlation Notes**: brief bullet per candidate covering L/S split,
   concentration, look-ahead/entry-op/hold-cap, and same-instrument / top-book correlations.
4. **Book Sim & Two-Step Underwater MC Comparison** (only if ≥1 candidate reached MC):
   side-by-side tables for `2020-08-01 → yesterday` and `2024-01-01 → yesterday`
   (`arm | N | ret | SR | maxDD | worst day close/intra | 2-step pass±SE | daily DQ | total DQ | med/p95 days`),
   plus the bootstrap caveat.
5. **Action Prompt**: if any **ADD** or **SWAP** is recommended, list the exact
   sleeve ID(s) (and incumbent to retire for swaps) and ask for explicit `"yes"`
   confirmation before running `sleeve-ops` deploy mode.
