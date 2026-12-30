---
name: sleeve-ops
description: Evaluate a candidate strategy, Monte-Carlo the book against prop-firm rules, or deploy/retire a sleeve in deepseek-oanda-trading. Use when the user pastes a strategy id ("check this strategy <id>"), asks whether a sleeve should be deployed/retired/swapped, asks about prop-challenge sizing or drawdown odds, or asks to ship the book to the ds81 prop runner. Covers evaluate / montecarlo / deploy modes.
---

# sleeve-ops

Three modes over one pipeline: **evaluate → montecarlo → deploy**. Read only the
reference for the mode you're in.

| Ask | Mode | Reference |
|---|---|---|
| "check this strategy `<id>`", swap-or-add, retire-or-keep | evaluate | `references/evaluate.md` |
| prop-challenge sizing, DD odds, "can we scale up", pass probability | montecarlo | `references/montecarlo.md` |
| "deploy it", "retire `<id>`", "ship to the prop runner" | deploy | `references/deploy.md` |
| change broker/venue, move hosts, "switch to FIX/cTrader" | migrate | `references/deploy.md` §D |

A full candidate review normally runs all three: evaluate the candidate → if it
passes, re-run montecarlo because the sleeve count changed → then deploy.

## Invariants (all modes)

- **`./venv/bin/python`**, never bare `python3`. Run from the repo root.
- **`source ~/.zshrc` first** for anything that fetches candles — OANDA creds live
  there, not in the environment. Without them `get_candles_date_range` silently
  returns partial data and sleeves drop out of the rebalance.
- **Cap output**: `... 2>&1 | tail -60`, or redirect to a temp file and grep.
  These scripts print hundreds of lines and every one is re-billed on later turns.
  Strip library noise with `grep -viE 'NotOpenSSL|Injected|Fetching|SettingWith'`.
- **Never deploy or retire without an explicit "yes"** naming the sleeve. Evaluation
  and Monte Carlo are read-only and need no confirmation; deploy risks real money.
- **Never commit the working `pipeline.db`** (273 MB). See `references/deploy.md`.
- **Reconstruct, don't assert.** Every claim about a strategy's behaviour comes from
  a run you did in this session. Two reconstruction bugs have each produced a wrong
  deploy decision — `references/evaluate.md` has both.

## Numbers that go stale — recompute, never quote

These change whenever the book changes. If you need one, run the command; do not
carry the value in from memory or from this file.

| Quantity | Command |
|---|---|
| Deployed risk (the book's true magnitude) | `ssh ds81 'python3 -c "import json;print(sum(json.load(open(\"/srv/ctrader/data/portfolio_state.json\"))[\"weights\"].values()))"'` (never read the stale repo `portfolio_state.json`) |
| Live sizing / guard knobs | `./scripts/ds81_probe.sh risk` (reads `/srv/ctrader/env` on ds81) |
| Worst day / total DD / daily margin | montecarlo mode, real-sized path |
| Live prop sleeve count | `ssh ds81 'sqlite3 /srv/ctrader/data/pipeline.db "select count(*) from strategies where status=\"paper_trading\""'` |

**Sleeve count N is a magnitude lever, not just a redistribution knob.**
Always check live `CLUSTER_CAP` in ds81 `/srv/ctrader/env` and the live weights in
`/srv/ctrader/data/portfolio_state.json` before quoting any magnitude. Historically
`CLUSTER_CAP` was raised to **99** (disabling cluster caps so `_apply_cluster_caps` is
inert and weights are plain equal risk; re-enabling cap 3 on the 38-sleeve book measured
**Sharpe 0.270** vs **0.837** flat on 2021-01-01..2026-11-28). When a cluster cap IS
binding, `portfolio._apply_cluster_caps` uses `cap_frac = CLUSTER_CAP/n` and does **not**
renormalise — risk freed by a binding cap is dropped, not redistributed. So adding
a sleeve to a capped cluster *shrinks the whole book*, and removing sleeves inflates
every remaining position. Any deploy or retire must re-check deployed risk above;
if it moved, rescale `BASE_RISK` / `BOOK_SCALE` to hold it constant. (Measured 2026-07-25:
going from 25 sleeves to 7 "best per cluster" would have silently multiplied position
sizes ~2.6× with `RISK` untouched.)

## Binding config — do not relitigate

**Magnitude is `BASE_RISK × BOOK_SCALE`** — `fix_runner.py` reads
`os.getenv('BASE_RISK')` and `os.getenv('BOOK_SCALE')` (default 1.0), and sizes every
trade at `EFF_RISK = RISK * BOOK_SCALE`; the container prints the pair on startup as
`RISK/trade=… x BOOK_SCALE … = EFFECTIVE …`. `BOOK_SCALE` is the book's heat multiplier
(`tests/test_book_scale.py`), and the sanctioned use is compensating a weight-vector
change without touching the measured `BASE_RISK` ladder. Two names that look like the
knob are not it: `FIX_RISK` is RETIRED, and `RISK_PER_TRADE` is read only by
`scripts/book_watch.py`.

**`/srv/ctrader/env` on ds81 is the sole source of truth for live prop sizing and carry
knobs — never assume the repo `.env` matches it.** Local `.env` is vestigial for the
prop book (`docker compose --env-file /srv/ctrader/env ...` is mandatory so compose never
interpolates `.env`). Read the live pair before every sizing or MC run via
`./scripts/ds81_probe.sh risk` (or `ssh ds81 'grep -E "^(BASE_RISK|BOOK_SCALE|CLUSTER_CAP|ROLL_FLAT|WEEKEND_FLAT)=" /srv/ctrader/env'`),
pass the live values explicitly via `--risk` / `--book-scale` to the sim harnesses, and
state which values you used.

**Do not scale up blindly.** The daily-DD margin is thin and a multiplier is the fastest
way to an instant DQ. Any sizing change requires a fresh real-sized cTrader sim +
underwater Monte Carlo run (`references/montecarlo.md`).

`CLUSTER_CAP` is read at `portfolio.py` load, while `fix_runner` reads the **baked
weights** in `/srv/ctrader/data/portfolio_state.json` — changing the cap does nothing
until you regenerate and ship `portfolio_state.json`.

**Env-only change on ds81:** edit `/srv/ctrader/env` on ds81, then recreate the container
with `sg docker -c "docker compose --env-file /srv/ctrader/env up -d"` (a SIGHUP book
reload only reloads `pipeline.db` and `portfolio_state.json`, not container env vars).
Confirm `FIX_RUNNER_PROCS=1` and the startup `RISK/trade=… x BOOK_SCALE … = EFFECTIVE …`
line via `./scripts/ds81_probe.sh health-probe` and `./scripts/ds81_probe.sh logs`.

## Repo map

| File | Role |
|---|---|
| `evaluate_strategy.py` | the one-command review lens |
| `causal_audit.py` | causal-return-collapse (severity ranking for look-ahead) |
| `final_holdout.py` | the locked holdout — run once, for one winner |
| `sleeve_health.py` | live-sleeve grading (`--rank` ranks candidates vs book) |
| `decay_scan.py` | book-wide RECENT30 decay: retire and restore candidates |
| `stress_book.py` | correlated-drawdown / same-direction alignment gate |
| `book_simulator.py` / `oanda_book_simulator.py` | real-sized book sim (`ctrader_costs.py` + `ctrader_cost_card.json`) — the only trustworthy return curve |
| `scripts/prop_guarded_mc.py` / `scripts/prop_realsim_mc.py` | prop-rule Monte Carlo over that curve |
| `scripts/build_deploy_db.py` | compact deployment DB builder |
| `scripts/deploy_book_local.sh` | ship compact DB + `portfolio_state.json` to ds81 (SIGHUP live reload) |
| `scripts/ds81_probe.sh` | read-only ds81 health/logs/risk/state probe |
| `portfolio.py --write` / `run_portfolio.sh` | regenerate `portfolio_state.json` |
| `pipeline_utils.py` | `start_live_trading`, `retire_strategy`, `get_strategy_by_id` |
