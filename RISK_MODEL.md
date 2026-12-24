# Prop risk model — measurement and recommendation

Built 2026-08-07 on branch `research/prop-risk-model`. Target: The5ers $100k two-step
(+10% then +5%), 3% daily DD, max loss as UNDERWATER drawdown (10% off the running
equity peak, trailing up — corrected 2026-11-24; the "static $10,000 re-basing each
step" reading this document was built on was wrong), unlimited time, 50% consistency.

Reproduce everything here with:

```bash
./venv/bin/python scripts/risk_model_sim.py --check-baseline      # C1
./venv/bin/python scripts/risk_model_sweep.py --out /tmp/frontier.csv
```


> ⚠ **EVERY NUMBER BELOW PREDATES THE 2026-11-24 RULE CORRECTION** (static floor
> → underwater), the 2026-08-17 carry policy, the current sleeve set, and the P0/P1
> simulator & Monte Carlo upgrades (same-bar entry PnL/MAE/stop checks, gap-through-stop
> fills, separate `realized_balance` + `day_base = max(realized_balance, pre_equity)`
> tracking, `--halt-resume wait` default, joint intraday MC checks, and
> circular/stationary bootstrap). Under the actual underwater rule, the 10% floor trails
> continuously with every new equity high rather than jumping at step 1. Every absolute
> ruin/DQ/day figure below must be re-measured before quoting.
---

## The recommendation, in one line

**Equal weight (cluster cap 3.0) scaled to `ws = 1.10`, `BASE_RISK` unchanged at
0.005.** Expected ~238 days to funded against ~494 today, PF 1.55 against 1.43, risk
of ruin 0.34%.

| | current | recommended |
|---|---|---|
| weight vector | inverse-vol x conviction | **equal, cluster-capped** |
| `ws` scale | (n/a) | **1.10** |
| `BASE_RISK` | 0.005 | 0.005 (unchanged) |
| `PROP_GUARD_EVERY` | 5 (300s) | **1 (60s)** |
| E[days to funded] | ~494 | **~238** |
| profit factor | 1.43 | **1.55** |
| risk of ruin | 0.23% | **0.34%** |
| intraday worst day | -1.85% | -2.71% |
| room inside the 3% wall | 1.15pp | **0.29pp** |

**Why 1.10 and not higher.** The intraday tail crosses the 3% wall at **ws ~1.17**,
and that crossing is also where ruin turns steep (0.40% -> 0.55% for 7 days, 2.7 SE).
1.15 leaves only 0.04pp of room — no margin at all on a bound that is itself an
estimate. 1.10 leaves 0.29pp, seven times the buffer, for 7 days. Above 1.20 the
conservative bound is already past the wall.

**Ruin is now ENTIRELY the account drawdown.** With the guard armed, daily-wall ruin
measures 0.000% at every level tested — the breaker does that job. 100% of residual
ruin is the 10% UNDERWATER floor, which the guard is far worse at catching because it
accumulates over weeks rather than crossing a line in one session. See
`scripts/prop_ruin_mc.py`.

**Historical note (superseded `step` model):** An earlier draft treated step-1 completion
as a discrete floor re-base from 90,000 to ~99,000. Under the actual **underwater** rule
(`--total-mode underwater`), the 10% floor trails continuously with the running equity peak
throughout step 1 and step 2 — there is no banked cushion above 10% at any point, so
*any* post-peak drawdown threatens termination.

## The full recommendation

**Fix the ALLOCATION, not the scalar.** Replace the inverse-vol × conviction weight
vector with **equal weight, cluster caps retained**, and leave `BASE_RISK` at 0.005.

| | now | equal weight + cap 3.0 | equal weight, no cap |
|---|---|---|---|
| worst day, intraday | −1.85% | −2.90% | −2.89% |
| return over the window | +21.2% | +48.5% | +68.5% |
| Sharpe | 1.890 | 2.423 | 2.659 |
| **median days to funded** | 494 | **234** | **179** |
| DQ probability | 0.04% | **0.12%** | 0.94% |

Recommended: **equal weight + cluster cap 3.0**. It beats the scalar-only
recommendation below on *both* axes — 234 days against 298, at 0.12% DQ against
1.10% — and keeps the cluster insurance. Dropping the cap entirely reaches 179 days
but costs 8x the DQ and removes protection against a correlated-cluster event that
has not occurred in this sample.

This needs a **code change** to `portfolio.py` (the weight computation), unlike the
scalar change below. See *Cutover*.

### The superseded scalar-only recommendation

Kept because it is still the right answer if the allocation is left alone:
**`BASE_RISK` 0.005 → 0.0080**, `PROP_HALT_FRACTION` at 0.80, no account-aware
components. 298 days at 1.10% DQ, no code change. Both allocation options above
dominate it.

| | now | recommended |
|---|---|---|
| `BASE_RISK` | 0.005 | **0.0080** |
| worst day, close-to-close | −1.56% | −2.44% |
| **worst day, intraday** | **−1.85%** | **−2.88%** |
| median days to funded | 494 | **298** |
| DQ probability | 0.04% | 1.10% |
| depends on the breaker firing? | no | **no** |

That is **~196 days saved, about 40% faster**, and it is the *last rung that does not
depend on the guard*. Everything above it does, sharply.

### Why 0.0080 and not higher

0.0080 is the highest level whose **intraday** worst day (−2.883%) stays inside the
3% wall. One rung up, 0.0085 reaches −3.030% — a wall breach on the historical worst
day by itself, with no bad luck required.

This distinction only exists because the intraday low is now measured. Every prior
number in this repo was close-to-close, which reports 0.0085 as −2.563% and therefore
safe. It is not; the firm judges the floating low "at any point during the day".

The guard-mode sweep confirms where the cliff is:

| `BASE_RISK` | DQ, guard works | DQ, guard misses 25% | DQ, **no guard** |
|---|---|---|---|
| 0.0080 | 1.10% | 1.10% | **1.10%** |
| 0.0090 | 1.92% | 1.92% | **1.92%** |
| 0.0100 | 2.32% | 12.64% | **36.08%** |
| 0.0120 | 3.46% | 12.14% | **33.34%** |

At and below 0.0090 the guard is irrelevant — the tail never reaches the wall, so all
three columns agree. At 0.0100 survival becomes almost entirely a bet on the breaker.
That bet is currently unbacked: **the guard has never fired in this book's history**
(zero days past the halt line at current sizing), and the `halt-set` dry run proving
the flatten path end to end is still outstanding.

### If you want to go faster than 0.0080

0.0090–0.0095 buys another 30–44 days (268 / 254) at ~1.9–2.2% DQ, and is still
guard-independent. **Do this only after the `halt-set` dry run lands**, not because
the guard is needed at that level, but because 0.0095 sits one rung from the cliff and
you do not want the breaker's first ever real firing to be the one that matters.

Do **not** go to 0.010+ until the guard has demonstrated a real flatten.

### Do not raise `PROP_HALT_FRACTION`

0.90 is actively dangerous: halting at −2.70% plus the modelled 0.4pp slip means being
caught at −3.10%, *past* the wall. Measured DQ at 0.010 goes 2.32% → **36.08%**. The
guard fires too late to save anything. 0.80 is correct; 0.70 is marginally better only
above 0.010 (2.86% vs 3.46% at 0.012) and identical at every level below.

---

## The allocation, which is where the real money was

The first pass of this work only moved the scalar in
`base_risk x ws x corr x kelly x decay`, leaving `ws` — inverse-vol x conviction,
cluster-capped — untouched. That was the wrong thing to optimise.

The binding constraint is a QUANTILE (3% on one day) and the worst day is a
CO-MOVEMENT event. Inverse-vol uses only the diagonal of the covariance matrix, so it
cannot see co-movement at all, and the one correlation control in the runtime (the
`corr_scale` peer haircut) is independently measured inert. The book has no
correlation-aware risk control anywhere.

`scripts/risk_alloc_lab.py` rescales every candidate weighting to the CURRENT book's
CVaR — equal tail, equal distance to the wall — so the mean-return column is
like-for-like. Ranked out of sample (weights fit on 2024-01..2025-04, scored on
2025-04..2026-08), by return per unit of tail:

| shape (fit on first half only) | OOS return/tail | vs current |
|---|---|---|
| **equal weight** | 0.0706 | **+45.0%** |
| inverse vol | 0.0638 | +31.1% |
| ERC / risk parity (shrunk) | 0.0637 | +30.9% |
| current, conviction removed | 0.0576 | +18.3% |
| min CVaR | 0.0538 | +10.5% |
| current | 0.0487 | — |
| min variance (shrunk) | 0.0424 | **-12.8%** |

**In-sample ranking is a trap here and the OOS split is what to trust.** In sample,
min-CVaR shows +192% and ERC beats equal weight; out of sample min-CVaR collapses to
+10.5% and ERC falls to mid-pack. Both fit parameters on the same 674 days they are
scored on. **Equal weight has zero parameters and cannot overfit**, which is why it
wins the honest test and why it is the recommendation.

### The mechanism is anti-selection, not double-counted volatility

The obvious hypothesis — that ATR sizing already normalises volatility, so inverse-vol
weighting applies it twice — is WRONG and the correlations say so:

| layer | corr w/ sleeve vol | corr w/ sleeve Sharpe |
|---|---|---|
| pre-conviction (inv-vol x cluster cap) | -0.007 | **-0.382** |
| conviction multiplier alone | +0.358 | +0.248 |
| final `weight_scale` | +0.260 | -0.058 |

The pre-conviction layer is already vol-NEUTRAL (-0.007), so nothing is
double-counted. What it does instead is **give less weight to higher-Sharpe sleeves**
(-0.382). The conviction layer then partially corrects that (+0.248) while pushing
weight toward higher-VOLATILITY sleeves (+0.358). The two layers fight, and what
survives is a **25x weight spread** (0.046 to 1.174) that is uncorrelated with sleeve
quality (-0.058) — concentration with no return to show for it.

Mean pairwise sleeve correlation is **+0.021**. These sleeves are close to
independent, and diversification is this book's single largest asset. The weight stack
was spending it.

At the SAME intraday tail, decomposed:

| weight shape | return | Sharpe | median days |
|---|---|---|---|
| current (conviction+decay+cap) | +37.9% | 1.902 | 293 |
| current, conviction removed | +51.2% | 2.195 | 228 |
| ERC / risk parity | +67.1% | 2.671 | 192 |
| equal weight | +70.2% | 2.643 | 176 |

**The conviction overrides alone cost 65 days** (293 -> 228); the inverse-vol shape
costs another ~36-52 on top. Roughly half the damage each.

One fairness note: the per-sleeve Sharpes above are IN-SAMPLE over the full window,
and each conviction value was set at a specific past moment for a reason that may have
been correct then. The measured net effect over this window is what it is, but this is
not evidence that any individual override was a mistake when it was made. Equal
weight's virtue is precisely that it does NOT select on Sharpe.

## What the components were worth

The account-aware model was the point of the exercise. Measured, almost all of it is
either untestable on this data or dominated by simply moving the scalar.

| | verdict | evidence |
|---|---|---|
| **M1 scalar** | **adopt** | the only real lever; see above |
| M2 realised-loss throttle | **untestable** | not rejected — see below |
| M3 cushion ramp | **reject** | dominated |
| M4 endgame de-risk | marginal | 389 days @ 0.06% DQ vs plain 0.006 at 402 days @ 0.04% |
| M5 consistency governor | conditional | the one keeper, see below |
| M6 cluster cap | **reject** | a substitute for the scalar, not a complement |
| Underwater throttle (`m_underwater_throttle`) | **opt-in overlay** | implemented in `prop_risk_model.py` + `fix_runner.py` (`PROP_UW_THROTTLE=1`, default off) |
| Aggregate open-risk cap (`max_open_risk`) | **opt-in overlay** | implemented in `prop_risk_model.py` + `fix_runner.py` (`PROP_MAX_OPEN_RISK>0`, default off) |

**M2 is unmeasurable, not wrong.** Sizing happens once per bar, at the open, when
`day_low == day_base` (unless overnight floating loss pushes `realized_balance > pre_equity`,
in which case `day_base = max(realized_balance, pre_equity)` already consumes part of the
daily budget before the open). When `day_low == day_base`, `daily_budget_used` is 0 at the
moment the model is consulted, `m_throttle` is 1.0, and `admit_open` cannot refuse anything
because `MAXRISK = 0.02` is below the 2.4% budget. Phase B confirmed it on the pre-`realized_balance`
sim. Shipped off, flagged untested.

**M3 is dominated and inert under underwater drawdown.** Ramp at 0.0075 gave 233 days at
1.34% DQ vs plain `BASE_RISK=0.011` at 218 days / 0.82% DQ under the old static model; under
the actual underwater rule there is no banked static cushion above peak, so `m_ramp` never
engages. Use `m_underwater_throttle` (de-risking as underwater DD deepens) rather than ramping up.

**M5 is the one component worth keeping.** At 0.0075 it costs 103 days but takes DQ to
0.00% *and improves the intraday tail* (−2.686% → −2.170%), because throttling after a
record day suppresses exactly the days that produce the tail. Against plain 0.005 it
is **57 days faster at equal DQ**. It is off in the recommendation because at 0.0080
the tail is already inside the wall, but it is the right lever if you later want a
lower-tail variant without giving back all the speed.

**M6 is a substitute, not a complement.** `cluster_cap=1.5 @ 0.010` gives 293 days /
−3.009% intraday; `cluster_cap=2.0 @ 0.0085` gives 288 days / −3.030%. Same book, same
place on the frontier. Tightening the cap buys no diversification benefit — it just
dials magnitude, slightly worse than the scalar does.

---

## Findings that contradict the record

Three standing claims did not survive measurement.

**1. "0.0075 sits BELOW the halt level, so it reaches 334 days with NO guard
dependency."** (`montecarlo.md`) This is a close-to-close artifact. On the intraday
low, 0.0075 is −2.686% and 0.0070 already crosses the −2.40% halt line once. The
guard-independence claim is right for a different reason than stated — the tail stays
inside the *wall*, not inside the *halt line*.

**2. "~20.7% of book days open after a >1-day calendar gap ... a Sunday open past the
halt is uncatchable."** The gap count reproduces exactly (139 days, 20.6%), but the
tail is not there:

| | worst day | mean |
|---|---|---|
| follows a calendar gap (n=139) | **−0.582%** | +0.017% |
| no gap (n=535) | **−1.558%** | +0.032% |

Every dangerous day in 2.5 years was an ordinary intraday move on a normal session —
precisely what a 5-minute sampled breaker can catch. The gap caveat is real in
principle and empirically weak on this book.

**3. Consistency does not bind.** Expected to be a raised bar that delays approval;
measured delay is **0 days at every risk level**. Required profit from the best-day
ratio runs $2.1k–$5.1k against a $10k target. The 50% cap is simply not close.

---

## Caveats that survive

**The MC breaches on close-to-close returns; the firm breaches on the intraday low.**
Every DQ figure in `frontier.csv` is therefore optimistic. The intraday column is the
honest tail measure and is what the recommendation was sized against — that is why the
recommendation is 0.0080 and not the 0.0095 the frontier's own DQ column would allow.

**The ceiling rests on one day.** The worst day (−1.558%, 2024-06-06) is 1.67× the
second worst (−0.931%); p0.1 is −1.136%. This repo's own rule says a worst-day figure
resting on 1 vs 2 events is a single-day artifact. Every number scaled from it inherits
that fragility, and a block bootstrap **cannot** produce a day worse than the one
observed. A 0.00% breach rate means "no resampled day exceeded the observed worst".

**Regime structure changes the risk, not the speed.** This book's returns are
non-stationary in the mean (+3.10% over the first 300 bars, +10.33% in the next 100)
with ~zero daily autocorrelation. Preserving more of that structure (`block=60` vs
`block=10`) barely moves median days (298 vs 292 at 0.0080) but **roughly triples DQ**
(1.10% vs 0.12%). All headline figures here use `block=60`, the conservative choice.
An earlier reading of this — that the bootstrap understates *time* — was wrong; it
understates *DQ risk*.

**The guard is not free, and now it is measured.** On the real path, `montecarlo.md`'s
"cost is not modelled anywhere" is now modelled:

| `BASE_RISK` | halts over 674 bars | terminal equity cost |
|---|---|---|
| 0.0075 | 1 | −0.39% |
| 0.0100 | 2 | −1.84% |
| 0.0120 | 6 | **−5.05%** |

This cost is *not* inside the frontier's day-counts, so real days at high risk are
worse than the table says — another reason the cliff above 0.010 is steeper than it
looks.

**Smaller ones (historical 2026-08-07 sweep).** `paths=5000` (not 20000), so a 1% DQ
had SE ≈0.14pp — rank on these, do not quote two decimals. `CLUSTER_CAP` upward
(2.5, 3.0) was **not measured** in that original sweep because the cap does not
renormalise, so pre-cap weights were unrecoverable from `portfolio_state.json` alone
(see `montecarlo.md` for later explicit cap-3.0 measurements).

---

## Cutover

### Allocation change (implemented in `portfolio.py`)

`WEIGHTING=equal` plus `_apply_cluster_caps` is now implemented in `portfolio.py` (with
explicit DB `instruments` mapping and conditional active-day correlation flagging). Any
weight or sleeve change still requires rebuilding `portfolio_state.json`, shipping the
compact DB + state to production, and reloading the live runner (SIGHUP via
`./scripts/deploy_book_local.sh` on ds81; restart `com.lich.papertrading` on Mac for
the local OANDA paper book).

**Keep cluster caps active.** They are out-of-sample insurance. Check the live value in
ds81 `/srv/ctrader/env` rather than assuming `.env` matches production.

### The conviction overrides: mostly answerable, and mostly obsolete

An earlier draft of this document deferred the conviction question to human
judgement, on the grounds that the overrides "encode reasons the data cannot see".
That was wrong on two counts: the reasons are written in the `CONVICTION` dict as
comments, and the main one is testable. Reading them, the overrides fall into three
families.

**Family A — explicit corrections FOR the inverse-vol layer (8 sleeves).** The
comments say so directly: *"it's the lowest-vol sleeve so inverse-vol would otherwise
over-weight it"*, *"Low-vol pair -> inverse-vol over-weights (eurjpy i8 trap), 0.2
landed 0.636x so trimmed to 0.13 -> ~0.41x"*, *"flat 96% of the time -> tiny realized
vol -> inverse-vol massively over-weights it"*. These are not independent information;
they are manual patches for the layer being removed, and the operator is visibly
back-solving a target `weight_scale`. Under equal weight the distortion is gone, so
carrying the patches over would double-correct. **Drop.**

**Family C — decay / REVIEW trims (9 sleeves).** These fire on a trailing 6-month
Sharpe, which is a forecast, and `scripts/conviction_forward_test.py` tests it:

| trailing 6mo Sharpe quartile | forward 3mo Sharpe |
|---|---|
| Q1 worst (-1.96) | **+2.10** |
| Q2 (+0.56) | +1.24 |
| Q3 (+2.11) | +1.50 |
| Q4 best (+4.84) | **+0.65** |

The signal is ANTI-predictive (pearson -0.127). Sleeves below the -1.0 trigger go on
to earn **+1.95 forward Sharpe against +1.25 for everything else** (diff +0.70,
t=+2.99). The trims cut sleeves immediately before they recover — consistent with the
standing record that one decay verdict cannot decide retire-or-keep. Note the windows
overlap, so effective n is well below 1224 and the p-values are optimistic; the
monotonic quartile ordering is the robust part. **Drop.**

**Family B — "unproven live" incubation (3 sleeves in the current book: `ethusd
i23` 0.40, `btcusd i9` 0.75, `de30eur i19` 0.70).** This is the one family return data
genuinely cannot settle, because it is about EXECUTION risk on new instrument families
and 2-leg spreads — fill quality, not edge. Keeping them costs **21 days** (261 ->
282) and DQ 0.04% -> 0.16%.

**Recommendation: drop Families A and C, keep Family B if the incubation policy still
stands.** 21 days is a cheap premium on an operational unknown, and it is the only
part of this that is a judgement call rather than a measurement.

### Changing production sizing knobs on ds81 (Zeabur is retired)

Production runs in Docker container `ctrader-runner` on **ds81 (`/srv/ctrader`)** — see
`AGENTS.md`. Sizing knobs (`BASE_RISK`, `BOOK_SCALE`, `FIX_MAXRISK`, `PROP_UW_THROTTLE`,
`PROP_MAX_OPEN_RISK`, `PROP_HALT_FRACTION`, etc.) live in `/srv/ctrader/env` (600):

```bash
# Edit /srv/ctrader/env on ds81, then recreate container with that env file:
sg docker -c "docker compose --env-file /srv/ctrader/env up -d"
# For book/weight changes (compact DB + portfolio_state.json), use live reload:
./scripts/deploy_book_local.sh --reason "what changed" --db /path/to/deploy.db --state /path/to/portfolio_state.json
```

Then re-run against the live state and knobs, because every figure moves with the sleeve count:

```bash
./venv/bin/python stress_book.py
./venv/bin/python scripts/risk_model_sweep.py --out /tmp/frontier.csv
```

`FIX_MAXRISK` stays 0.02 — it is a per-trade ceiling that rarely binds on its own (use
opt-in `PROP_MAX_OPEN_RISK` if you want an aggregate open-risk cap across positions).
Verify `CLUSTER_CAP` in `/srv/ctrader/env` before quoting any magnitude.

**This is a trading action.** Changing `BASE_RISK` or `BOOK_SCALE` changes every new
position's size on the next pass.
