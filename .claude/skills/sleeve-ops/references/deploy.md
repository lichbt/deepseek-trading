# deploy — activate, ship to ds81, retire

**Requires an explicit "yes" naming the sleeve.** Never infer approval from a
positive evaluation.

## Production runtime: ds81 Docker container (`ctrader-runner`)

The prop runner is a Docker container on ds81 (`/srv/ctrader`), running cTrader Open API
execution (`VENUE=ctrader`, `RUNNER_MODE=cron`). Zeabur is retired and its scripts
(`deploy_book.sh`, `zeabur_interlock.sh`, `pod_remote.py`) have been removed.

| what | where |
|---|---|
| container | `ctrader-runner` (`docker-compose.yml`, image `ctrader-runner:latest`) |
| env | `/srv/ctrader/env` (600) — sole source of truth for sizing, guard, and carry knobs |
| volume = the book | `/srv/ctrader/data`: `pipeline.db`, `portfolio_state.json`, `fix_runner_state.json`, `.ctrader_tokens.json`, `prop_guard_state_ctrader.json`, `roll_flat_state.json`, `weekend_flat_state.json`, `ctrader_cost_card.json`, `last_pass.json` |
| daily pass | host root cron `15 * * * * /usr/local/bin/trade_trigger.sh` (acts only in `01:00` UTC hour → `01:15 UTC`), installed by `scripts/ds81_install_cron.sh` |
| read-only probe | `./scripts/ds81_probe.sh {health-probe\|logs [n]\|risk\|guard-state\|state}` |

### Ship a book change (one command on ds81)

Put the change in the research DB first (`start_live_trading(id)` / `promote_sleeve(id)`
or `retire_strategy(id, reason)`), regenerate weights (`portfolio.py --write` /
`run_portfolio.sh`), build the compact DB (`scripts/build_deploy_db.py --out /tmp/deploy.db`),
copy `/tmp/deploy.db` + `portfolio_state.json` to ds81, and run on ds81:

```bash
./scripts/deploy_book_local.sh --reason "what changed and why" \
    --db /tmp/deploy.db --state /tmp/portfolio_state.json
```

What `deploy_book_local.sh` does:

1. refuses inside the `01:05-01:35 UTC` pass window (`FORCE=1` overrides),
2. validates that every `paper_trading` sleeve in `--db` has a weight in `--state`,
3. backs up `pipeline.db` and `portfolio_state.json` to `.prev` in `/srv/ctrader/data` and
   installs the new pair (`fix_runner_state.json` is never touched, so open `pos_id`s survive),
4. sends `SIGHUP` directly to `fix_runner.py` (`fix_runner._apply_reload`) to reload sleeves
   and weights in place without dropping the broker session, and verifies `reloaded N ... sleeves`
   plus `FIX_RUNNER_PROCS=1` (falls back to stop/start if reload does not answer),
5. appends a line to `/srv/ctrader/data/deploy_book_local.log`.

Flags: `--dry-run` prints the plan without changing anything; `--no-restart` leaves the
container down for manual bring-up; omitting `--db` does a code-only restart on the DB
already in `/srv/ctrader/data`.

Rollback: restore `/srv/ctrader/data/pipeline.db.prev` + `portfolio_state.json.prev` via
`deploy_book_local.sh --reason "revert ..." --db /srv/ctrader/data/pipeline.db.prev --state /srv/ctrader/data/portfolio_state.json.prev`.

Code-only or env-only deploy on ds81:

```bash
sg docker -c "docker compose --env-file /srv/ctrader/env build && docker compose --env-file /srv/ctrader/env up -d"
```

Always pass `--env-file /srv/ctrader/env` — without it, compose interpolates the repo's
`.env`.

After a book change, rebuild the backtest snapshot and refresh the equity page through
the runner (never run `book_equity_page.py` live `main()` as a second process, because a
second cTrader auth evicts the runner's session):

```bash
docker exec ctrader-runner python scripts/build_book_backtest.py --out /data/book_backtest.json
touch /srv/ctrader/data/equity_now
```

## A. Activate on the paper book vs prop book

The two books are separated by DB status only (`run_paper_trading.sh`):

| status | book | consumer |
|---|---|---|
| `incubating` | local OANDA paper book (Mac), observe-only | `run_paper_trading.sh`, `incubation.py` |
| `paper_trading` | prop book (ds81 `ctrader-runner`) | `fix_runner.load_sleeves` |

`start_live_trading()` is a PROP-book call: it skips incubation and marks the sleeve
`paper_trading`. It does NOT put a sleeve on the paper book.

```bash
source ~/.zshrc

# 1. Paper book only (Mac): status -> incubating, create live_status row
./venv/bin/python -c "import pipeline_utils as p; p.start_incubation('<id>')"

# 2. Restart the OANDA paper book — it freezes its sleeve list at process start
launchctl kickstart -k gui/$(id -u)/com.lich.papertrading

# 3. Promotion (incubating -> paper_trading) when incubation tracks (>=5 judged active days):
# ./venv/bin/python -c "import pipeline_utils as p; p.promote_sleeve('<id>')"
# bash run_portfolio.sh 2>&1 | tail -40
```

**Reload/restart is mandatory on BOTH books, and not optional for a retirement either.**
`run_paper_trading.sh` queries `status='incubating'` once at startup; killing a single
`live_test` child does nothing because `spawn_trader` restarts it after 30s. On ds81,
`deploy_book_local.sh` SIGHUPs `fix_runner` to reload sleeves/weights in place (or
restarts the container). Until reloaded, a new sleeve never trades and a retired one
keeps trading and re-entering on signal flips.

Verify both took effect:

```bash
# OANDA paper book (Mac): live_test.py is spawned TWICE per sleeve (2N processes).
ps -eo args | grep -c '[l]ive_test.py'
sqlite3 pipeline.db "select count(*) from strategies where status='incubating';"
ps -eo args | grep '[l]ive_test.py' | grep -c '<new_sleeve_id>'      # expect 2
ps -eo args | grep '[l]ive_test.py' | grep -c '<retired_sleeve_id>'  # expect 0

# Prop book (ds81): loaded/reloaded sleeve count in container logs
./scripts/ds81_probe.sh logs 200 | grep -E 'cTrader-tradeable|reloaded' | tail -5
```

**Reloading or restarting does not start the sleeve trading.** Under `RUNNER_MODE=cron`
the runner boots/reloads and **waits** on `/data/trade_now`. Either wait for the `01:15 UTC`
cron pass, or trigger one pass explicitly on ds81 with `touch /srv/ctrader/data/trade_now`
(a TRADING ACTION). Confirm via `/srv/ctrader/data/last_pass.json` (`ok: true` and mtime
after the deploy) and no unconsumed `/srv/ctrader/data/trade_now`.

`run_portfolio.sh` sources `~/.zshrc` itself and runs `portfolio.py --write`. Without
OANDA creds a cold-cache run drops intraday sleeves and writes a *partial*
`portfolio_state.json` — check its output for dropped sleeves.

**Read the resulting `weight_scale`** (`own_weight × n_strategies`):

- **Deploying small?** Add the sleeve to `portfolio.CONVICTION` (`sid` → multiplier,
  default 1.0) before regenerating weights.
- **Counter-intuitive:** a *low-vol* sleeve is *over*-weighted by inverse-vol, so it
  needs a *smaller* multiplier. Iterate on observed `weight_scale` rather than guessing.

Then confirm deployed risk didn't shift unexpectedly (cluster caps do not renormalise
when binding), and re-run montecarlo mode plus `stress_book.py`.

### Carry scope — decide it BEFORE shipping, not after

A new sleeve's instrument may need adding to ds81's carry scopes. Read the live ones from
`/srv/ctrader/env`; never assume them:

```bash
ssh ds81 'grep -E "^(ROLL_FLAT|WEEKEND_FLAT|BASE_RISK|BOOK_SCALE)=" /srv/ctrader/env'
```

Carry scopes are container env vars, so changing them requires editing `/srv/ctrader/env`
and running `docker compose --env-file /srv/ctrader/env up -d` (SIGHUP does not reload env).

Which scope, if any:

- **Screen on realised carry, not on the ratio.** Carry ÷ round-trip is a *per-unit-held*
  quantity and says nothing about how much is actually held. Weight the ratio by the
  instrument's own `swap` line in a `scripts/risk_model_sim.py --charge-swap --charge-spread`
  run before believing it.
- **Most instruments belong in NO scope.** BTC/ETH (weekend exposure) and the eight FX
  pairs were measured and rejected for weekend-flat; `AU200` was dropped from the daily
  roll-flat default, while `LTC_USD` is mapped (`symbol_id 127`) and included in roll-flat
  defaults.
- **Energy instruments are opposite traps:**
  - **`WTICO_USD`:** accrues seven days a week plus Friday triple (~312%/yr of notional).
    **Any WTI deploy must add `WTICO_USD` to `ROLL_FLAT_INSTRUMENTS` in `/srv/ctrader/env`**
    before going live.
  - **`NATGAS_USD`:** wide round-trip spread (~0.393% of notional) means daily roll-flat
    loses outright and weekend-flat is too thin; do not assume "energy → roll-flat".
    Verify its live swap accrual (via `/srv/ctrader/data/ctrader_cost_card.json` and
    `scripts/swap_log.py --report`) before deploying a gas sleeve.

**Never arm a carry scope and size up in the same change.** Positions are already open
when a scope is armed, so the book runs unhedged at the new sizing until the leg first
fires (hours for roll-flat, up to a week for weekend-flat). Arm the scope, watch it fire
once in production, then size.

## B. Build the compact deploy DB (never commit working `pipeline.db`)

The local research `pipeline.db` is hundreds of MB; the deployed DB is ~200 KB containing
only `paper_trading` rows. **Never commit the working `pipeline.db`** and do not commit
`portfolio_state.json` or `fix_runner_state.json` on routine book deploys — ship the
artifacts directly to ds81 `/srv/ctrader/data` via `deploy_book_local.sh`:

```bash
./venv/bin/python scripts/build_deploy_db.py --out /tmp/deploy.db
ls -lh /tmp/deploy.db
```

`scripts/build_deploy_db.py` omits `sleeve_units` by default (`--no-units` behaviour), so
local OANDA units never leak onto the prop runner.

### Hard rails on ds81

- **ONE `fix_runner` PER ACCOUNT.** Two runners on the same cTrader account fight over
  positions and double effective size. Before starting `ctrader-runner`, ensure no other
  host or container is running `fix_runner.py`.
- **Never copy `fix_runner_state.json` onto a fresh volume.** A close aimed at a dead
  PosID can open an opposite position. Migrating an existing book means moving state AND
  DB together; a fresh volume must start flat with empty `{}` state.
- **Trigger-driven scheduling (`RUNNER_MODE=cron`):** host cron writes `/srv/ctrader/data/trade_now`
  at `01:15 UTC` (hourly cron with a UTC hour guard inside `/usr/local/bin/trade_trigger.sh`,
  because Debian/Ubuntu cron lacks `CRON_TZ`). The runner consumes `trade_now` before
  running and writes `/srv/ctrader/data/last_pass.json` on completion. An **unconsumed
  `trade_now`** means the runner is dead or wedged.
- **Container DNS:** `/etc/docker/daemon.json` needs `"dns": ["1.1.1.1","8.8.8.8"]` on ds81
  (LAN resolver is unreachable inside containers, breaking builds and OANDA calls).

## C. Retire

```bash
./venv/bin/python -c "import pipeline_utils as p; p.retire_strategy('<id>', reason='<why>')"
```

`retire_strategy(strategy_id, reason='manual_retirement', flatten=True, force=False)`.

**Leave `flatten=True`.** Retiring stops the paper sleeve's `live_test` loop, leaving any
open OANDA position unmanaged. The function flattens first and **raises on
`MARKET_HALTED`**; let it. A `MARKET_HALTED` abort leaves no pending flag in the DB —
retry when the session reopens. Use `force=True` only if the user explicitly accepts an
unmanaged residual.

After retiring, **restart the paper book (A)** if incubating, and **ship the updated
compact DB + `portfolio_state.json` to ds81 via `deploy_book_local.sh`**. Once the sleeve
leaves the prop DB, `sweep_orphans` cancels its stop and closes the cTrader position on
the next pass (`ProtoOACancelOrderReq` / `ProtoOAClosePositionReq`).

Then re-check deployed risk and re-run montecarlo — removing a sleeve inflates remaining
positions whenever a cluster cap binds.

Stranded OANDA paper units: `flatten_orphans.py` (OANDA only; prop uses `sweep_orphans`).

## D. Venue / host migration

When moving the prop runner to a new host or venue, follow this order:

1. **Prove the new venue end to end BEFORE touching the book.** Auth, reconcile, and a
   minimum-size round trip on an unused symbol (open with attached SL, read back, close
   by id) while confirming existing positions are untouched.
2. **Flatten first** (cancel resting stops, verify cancel, then close by id) so the new
   host can start with empty `{}` state rather than inherited broker state.
3. **Stop the old host and keep it stopped** (`docker compose --env-file /srv/ctrader/env stop`,
   disable its cron trigger, and confirm `ps aux | grep -c '[f]ix_runner.py'` is `0`).
4. **Seed `/srv/ctrader/data`** on the new host with the compact `pipeline.db`,
   `portfolio_state.json`, `.ctrader_tokens.json`, and empty `fix_runner_state.json` (only
   because the account is flat; for a normal sleeve deploy, NEVER wipe
   `fix_runner_state.json`). Install cron via `sudo ./scripts/ds81_install_cron.sh`.
5. **Bring up the new container** (`sg docker -c "docker compose --env-file /srv/ctrader/env up -d"`),
   trigger a pass, and verify from the BROKER: expected position count, every position
   carrying a broker `stopLoss`, and zero standalone stop orders.
6. **Restart once more and re-verify** that `broker_positions=N` matches `fix_runner_state.json`
   with no duplicate OPEN lines.

## Post-deploy checklist

1. `run_portfolio.sh` — no sleeves silently dropped.
2. Deployed risk re-checked — weight sum in the new `portfolio_state.json` vs live ds81
   before deploy; if magnitude moved, adjust `BOOK_SCALE` in `/srv/ctrader/env` and
   recreate the container.
3. Live sizing & carry knobs verified via `./scripts/ds81_probe.sh risk` and
   `ssh ds81 'grep -E "^(ROLL_FLAT|WEEKEND_FLAT)=" /srv/ctrader/env'`; startup/reload log
   agrees (`RISK/trade=… x BOOK_SCALE … = EFFECTIVE …`). No scope change shipped together
   with a size-up.
4. `stress_book.py` and real-sized cTrader montecarlo clean (worst day clear of −3% and
   underwater DQ acceptable).
5. **Paper book restarted** (if incubating changed) and **ds81 reloaded** via
   `deploy_book_local.sh`; `./scripts/ds81_probe.sh logs` shows the new sleeve count and
   no retired sleeve id.
6. **Pass receipt verified:** after the next `01:15 UTC` pass (or explicit `trade_now`),
   `./scripts/ds81_probe.sh health-probe` shows `LAST_PASS` `ok: true` dated after the
   deploy, `TRADE_NOW_PRESENT=0`, fresh guard state, and `FIX_RUNNER_PROCS=1`.
7. **State matches the broker:** `pos_id` count in `./scripts/ds81_probe.sh state` equals
   `broker_positions=N` in `./scripts/ds81_probe.sh logs`, every open position carries a
   broker-side SL (`stop@broker OK`), and zero naked pending stops. Never repair state
   from a count — read actual PosIDs from the broker snapshot.
8. **Backtest & equity page refreshed:** `build_book_backtest.py --out /data/book_backtest.json`
   and `touch /srv/ctrader/data/equity_now`.
