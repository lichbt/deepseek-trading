# AGENTS.md

Single entry point for agents in this repo. `CLAUDE.md` is retired; everything still current
from it lives here. Code-level docs: `ARCHITECTURE.md`, `CONFIGURATION.md`, `FILE_STRUCTURE.md`,
`RISK_MODEL.md`, `BACKLOG.md`.

## Repo status (2026-12-30)

- **ds81 (`/srv/ctrader`) is production for the prop book** — Docker container `ctrader-runner`,
  cTrader Open API execution. **Zeabur is retired** and its scripts/wrappers have been removed
  from the repo. Mac runs research and the OANDA paper book; this host does not rebuild the
  research DB.
- Prop book: live state lives on ds81 (`/srv/ctrader/data`). The repo's tracked
  `portfolio_state.json` is a stale committed snapshot (34 sleeves, last updated by `dfe204f` —
  deploys ship state directly to `/srv/ctrader/data` and do NOT commit it); never infer the live
  book or sleeve count from the repo copy. Read live weights/risk from ds81
  `/srv/ctrader/data/portfolio_state.json` and recompute from the research DB — never quote a
  stored number.
- Recent repo changes: risk-model P0/P1/P2 upgrades (`realized_balance`, underwater throttle,
  guard escalation, symlink-safe atomic state writes); `ctrader_costs.py` + boot-captured
  `ctrader_cost_card.json` + canonical `book_simulator.py`; roll-flat overhaul (25m lead,
  per-instrument spread-calm reopen, `LTC_USD` mapped/included, `AU200` dropped from daily RF
  default); intraday cadence, GT-Score, and cross-TF correlation fixes; C99 `_fast_kernels.c`
  (`fast_kernels.py`) for grid search, stops, and MC; optional single-pass `DIRECT_CODEGEN=1`
  (`direct_codegen.md`) and `META_REVIEW_LLM=0` / cooldown; `daily-sleeve-eval` skill; and
  PR `#82` cleanup (removed legacy Zeabur stack, retracted MC scripts, and dead code).
- Auto-research is hybrid: Mac owns `pipeline.db` and writes; ds81 runs a stateless validation
  worker out of `/home/btl/deepseek-trading-worker` (`scripts/research_worker.py` with concurrent
  per-job subprocess isolation — `RESEARCH_WORKER_CONCURRENCY=3`, file-backed IPC, HTTP 504
  recorded as `CODE_TIMEOUT` without local fallback; supervisor `scripts/ds81_research_worker.sh`,
  code/data snapshot pushed with `scripts/ds81_research_sync.sh`).

## Deploy a book change

Runtime at a glance:

| what | where |
|---|---|
| container | `ctrader-runner` (image `ctrader-runner:latest`, `restart: unless-stopped`) |
| compose | [`docker-compose.yml`](docker-compose.yml), build context = repo root |
| env | `/srv/ctrader/env` (600) — source of truth for sizing knobs |
| volume = the book | `/srv/ctrader/data`: `pipeline.db`, `portfolio_state.json`, `fix_runner_state.json`, `.ctrader_tokens.json`, `prop_guard_state_ctrader.json`, `roll_flat_state.json`, `weekend_flat_state.json`, `ctrader_cost_card.json`, `last_pass.json` |
| daily pass | host root cron `15 * * * * /usr/local/bin/trade_trigger.sh` (acts only in the 01:00 UTC hour; pass is 01:15 UTC), installed by [`scripts/ds81_install_cron.sh`](scripts/ds81_install_cron.sh) |
| FRED refresh | cron `40 3 * * *` → `docker exec ctrader-runner python -c 'import fred_events; print("fred releases", fred_events.refresh_release_dates())'`, installed by same script |

Ship a book change (compact DB built by `scripts/build_deploy_db.py` wherever research runs):

```bash
./scripts/deploy_book_local.sh --reason "what changed and why" --db /path/to/deploy.db --state /path/to/portfolio_state.json
```

It refuses inside the `01:05-01:35 UTC` pass window (`FORCE=1` overrides), replaces
`pipeline.db` and `portfolio_state.json` (keeping `.prev`), SIGHUPs the running runner to reload
sleeves/weights in place (`fix_runner._apply_reload`), and verifies `reloaded N ... sleeves` and
exactly one `fix_runner`; falls back to stop/start if reload does not answer. `--dry-run` prints
the plan; no `--db` means a code-only restart. Position state is never touched, so open
`pos_id`s survive.

Code change: `sg docker -c "docker compose --env-file /srv/ctrader/env build && docker compose --env-file /srv/ctrader/env up -d"` from repo root.

Rails:

- Never copy `fix_runner_state.json` onto a fresh volume: on this venue a close aimed at a dead
  PosID OPENS the opposite position (no REDUCE_ONLY over FIX). Migrating an existing book means
  moving state AND DB together. Never commit `fix_runner_state.json`.
- One `fix_runner` per account. Before starting this container, ensure no other runner is up
  (`docker compose stop` on ds81; no other host should run the prop book).
- Compose reads the repo's `.env` for interpolation unless told otherwise — always run it as
  `docker compose --env-file /srv/ctrader/env ...` (deploy script does).
- Container DNS needs `/etc/docker/daemon.json` `"dns": ["1.1.1.1","8.8.8.8"]`; the LAN resolver
  is not reachable from inside a container on this host, and pip install in a build fails
  without it.
- Verify after a pass: `/srv/ctrader/data/last_pass.json` (`ok: true` and its age), no unconsumed
  `trade_now`, guard state mtime inside the stale threshold.
- `pipeline.db` working copy is large and untracked in spirit — never commit it; deploy only the
  compact DB built by `scripts/build_deploy_db.py`.
- Paper book vs prop book separated by status only: `incubating` = local OANDA paper book;
  `paper_trading` = prop book (`fix_runner.load_sleeves`). `start_live_trading()` promotes onto
  the prop book directly and skips incubation.
- Paper book freezes its sleeve list at process start; restart `com.lich.papertrading`
  (`launchctl kickstart -k gui/$(id -u)/com.lich.papertrading`) after changing incubation sleeves.
- Do not run `book_equity_page.py` live `main()` as a second process while the prop runner is
  up: one cTrader account auth evicts the other session. Refresh through the runner instead:
  `touch /srv/ctrader/data/equity_now`; rebuild backtest snapshot with
  `docker exec ctrader-runner python scripts/build_book_backtest.py --out /data/book_backtest.json`
  after a book change.
- `scripts/deploy_book_local.sh` on ds81 is the only supported deploy path (the legacy Zeabur
  deploy scripts were removed in PR `#82`).

## Monitoring (who watches what)

| job | host | reads | cadence |
|---|---|---|---|
| `scripts/prop_health.py --source docker` | ds81 root cron | container state, `/proc` runner count, `/srv/ctrader/data` receipts + guard, container log, OANDA from inside the container | `7 */4 * * *`, log `/srv/ctrader/logs/health.log` |
| `scripts/book_watch.py` | Mac | paper (`incubating`) book + event calendar in the research DB | 4-hourly |
| `scripts/decay_watch.py` | Mac | decay verdicts in the research DB | unchanged |

- `prop_health.py` defaults to `--source docker`. Telegram creds for the ds81 job live in
  `/srv/ctrader/health.env` (600), sourced by `/usr/local/bin/prop_health.sh`. Missing file =
  the job runs and reports "NOT sent".
- `book_watch.py`'s prop-guard probe is opt-in (`--guard`, off by default, probing via
  `scripts/ds81_probe.sh`): ds81 owns production prop health, and the legacy Mac `prophealth`
  launchd wrapper has been removed.
- Wedge recovery: the Open API client discards its transport after `REQUEST_REBUILD_AFTER` (3)
  consecutive request timeouts, so the next call rebuilds instead of waiting forever;
  `guard_miss_streak` still restarts the container as the outer net. ds81 2026-12-02 needed a
  manual restart because interleaved successes reset the miss streak — that gap is why the
  timeout counter exists.
- Both watchers stay on the research DB on purpose: the deployed DB carries no `incubating`
  rows, so running `book_watch.py` against `/srv/ctrader/data/pipeline.db` would be permanently
  inert.

## Sleeve operations — always use the skill

`.claude/skills/sleeve-ops/` **is the entry point for evaluating, stress-testing, deploying and
retiring sleeves. Invoke it; do not re-derive any of this inline or from memory.** Three modes
over one pipeline, each with its own reference — read only the one for the mode you're in:

| Ask                                                       | Mode       | Reference                  |
| --------------------------------------------------------- | ---------- | -------------------------- |
| "check this strategy `<id>`", swap-or-add, retire-or-keep | evaluate   | `references/evaluate.md`   |
| prop sizing, DD odds, "can we scale up", pass probability | montecarlo | `references/montecarlo.md` |
| "deploy it", "retire `<id>`", "ship to the prop runner"   | deploy     | `references/deploy.md`     |

A full candidate review runs all three: evaluate → re-run montecarlo because the sleeve count
changed → deploy.

For daily morning triage of yesterday's / recent passed sleeves against the live ds81 prop book,
use `.agents/skills/daily-sleeve-eval/` (mirrored at `.claude/skills/daily-sleeve-eval/`), which
runs `daily_eval.py` strictly read-only to produce `ADD` / `SWAP` / `REJECT` verdicts.

### Verifying a strategy (evaluate mode)

`references/evaluate.md` holds the 6-check lens, the swap / keep-both / reject table, and **two
reconstruction gotchas that have each produced a wrong deploy decision**. That is the reason to
invoke it rather than improvise a check.

- **Reconstruct, don't assert.** Every claim about a strategy's behaviour must come from a run
  made in this session — never from stored scores, a previous session, or this file.
- **Evaluation is read-only** and needs no confirmation. Deploy and retire need an explicit "yes"
  naming the sleeve.
- `causal_audit.py` **cannot answer deploy-or-not.** It takes `--sids` but iterates
  `status='paper_trading'` *before* filtering, so passing an undeployed candidate's id yields an
  empty run. It answers retire-or-keep for a live sleeve only.
- **Never quote a stale number.** Deployed risk, worst day, sleeve count and cluster caps all
  move whenever the book changes — recompute them (SKILL.md lists the commands) instead of
  carrying a value in.
- **Never pin an end date** for decay checks. `evaluate_strategy.FULL_END` was once hard-coded
  and silently scored later runs on stale data.
