# AGENTS.md

Agent instructions for this repo live in `CLAUDE.md` (binding decisions, session-boot state,
sleeve ops). Read it first. This file is the entry point for agents that look for `AGENTS.md`,
and carries the deploy section so a session can ship a book change without digging through the
skill reference.

## Deploy a book change

**ds81 (`/srv/ctrader`) is production for the prop book** — cutover 2026-12-01 from the Zeabur
pod, which stays at `replicas=0` behind the `pods=0` interlock as warm standby. Execution is the
cTrader Open API. Research and the OANDA paper book live wherever research runs; this host does not
rebuild the research DB.

Runtime, at a glance:

| what | where |
|---|---|
| container | `ctrader-runner` (image `ctrader-runner:latest`, `restart: unless-stopped`) |
| compose | [`docker-compose.yml`](docker-compose.yml), build context = repo root |
| env | `/srv/ctrader/env` (600, copied from the Zeabur deployment — that is the source of truth for sizing knobs) |
| volume = the book | `/srv/ctrader/data`: `pipeline.db`, `portfolio_state.json`, `fix_runner_state.json`, `.ctrader_tokens.json`, `prop_guard_state_ctrader.json`, `roll_flat_state.json`, `weekend_flat_state.json`, `last_pass.json` |
| daily pass | host root cron `15 * * * * /usr/local/bin/trade_trigger.sh` (acts only in the 01:00 UTC hour), installed by [`scripts/ds81_install_cron.sh`](scripts/ds81_install_cron.sh) |

Ship a book change (compact DB built by `scripts/build_deploy_db.py` wherever research runs):

```bash
./scripts/deploy_book_local.sh --reason "what changed and why" --db /path/to/deploy.db --state /path/to/portfolio_state.json
```

It refuses inside the 00:05-00:35 UTC pass window (`FORCE=1` overrides), replaces `pipeline.db`
and `portfolio_state.json` (keeping `.prev`), SIGHUPs the running runner to reload sleeves/weights
in place (`fix_runner._apply_reload`), and verifies `reloaded N ... sleeves` and exactly one
`fix_runner`; falls back to stop/start if the reload does not answer. `--dry-run` prints the plan;
no `--db` means a code-only restart. Position state is never touched, so open `pos_id`s survive.

Code change: `sg docker -c "docker compose build && docker compose up -d"` from the repo root.

Rails:

- Never copy `fix_runner_state.json` onto a fresh volume: on this venue a close aimed at a dead
  PosID OPENS the opposite position (no REDUCE_ONLY over FIX). Migrating an existing book means
  moving state AND DB together.
- One `fix_runner` per account. Before starting this container, stop the other one:
  `./scripts/zeabur_interlock.sh on` (Zeabur), or `docker compose stop` (ds81).
- Compose reads the repo's `.env` for interpolation unless told otherwise — always run it as
  `docker compose --env-file /srv/ctrader/env ...` (the deploy script does).
- Container DNS needs `/etc/docker/daemon.json` `"dns": ["1.1.1.1","8.8.8.8"]`; the LAN resolver
  is not reachable from inside a container on this host, and pip install in a build fails without it.
- Verify after a pass: `/srv/ctrader/data/last_pass.json` (`ok: true` and its age), no unconsumed
  `trade_now`, guard state mtime inside the stale threshold.
- Rollback to Zeabur: `docker compose stop`, then `./scripts/zeabur_interlock.sh up` — but the
  Zeabur volume still holds the book from the cutover, so its DB is stale; ship the current
  compact DB with `deploy_book.sh` instead of just scaling up.

## Monitoring (who watches what)

| job | host | reads | cadence |
|---|---|---|---|
| `scripts/prop_health.py --source docker` | ds81 root cron | container state, `/proc` runner count, `/srv/ctrader/data` receipts + guard, container log, OANDA from inside the container | `7 */4 * * *`, log `/srv/ctrader/logs/health.log` |
| `scripts/book_watch.py` | Mac | paper (`incubating`) book + event calendar in the research DB | 4-hourly |
| `scripts/decay_watch.py` | Mac | decay verdicts in the research DB | unchanged |

- `prop_health.py` defaults to `--source docker`; `--source zeabur` still probes the standby pod
  over ssh. Telegram creds for the ds81 job live in `/srv/ctrader/health.env` (600), sourced by
  `/usr/local/bin/prop_health.sh`. Missing file = the job runs and reports "NOT sent".
- `book_watch.py`'s prop-guard probe is now **opt-in** (`--guard`) and off by default: ds81 is
  production, and probing the scaled-to-0 standby reads its frozen guard file as stale forever.
- The Mac-side `com.lich.prophealth` launchd job must stay UNLOADED — it would ssh-probe the
  standby and page "scaled to 0 — not trading" every 4 hours. ds81 owns that check now.
- Wedge recovery: the Open API client discards its transport after
  `REQUEST_REBUILD_AFTER` (3) consecutive request timeouts, so the next call rebuilds
  instead of waiting forever; `guard_miss_streak` still restarts the container as the
  outer net. ds81 2026-12-02 needed a manual restart because interleaved successes
  reset the miss streak — that gap is why the timeout counter exists.
- Both watchers stay on the research DB on purpose: the deployed DB carries no `incubating` rows,
  so running `book_watch.py` against `/srv/ctrader/data/pipeline.db` would be permanently inert.

History, Zeabur procedural detail and the old one-command flow (`scripts/deploy_book.sh`, still the
rollback path): `.claude/skills/sleeve-ops/references/deploy.md`.

## Sleeve operations — always use the skill

`.claude/skills/sleeve-ops/` **is the entry point for evaluating, stress-testing, deploying and retiring sleeves. Invoke it; do not re-derive any of this inline or from memory.** Three modes over one pipeline, each with its own reference — read only the one for the mode you're in:

| Ask                                                       | Mode       | Reference                  |
| --------------------------------------------------------- | ---------- | -------------------------- |
| "check this strategy `<id>`", swap-or-add, retire-or-keep | evaluate   | `references/evaluate.md`   |
| prop sizing, DD odds, "can we scale up", pass probability | montecarlo | `references/montecarlo.md` |
| "deploy it", "retire `<id>`", "ship to the prop runner"    | deploy     | `references/deploy.md`     |

A full candidate review runs all three: evaluate → re-run montecarlo because the sleeve count changed → deploy.

### Verifying a strategy (evaluate mode)

`references/evaluate.md` holds the 6-check lens, the swap / keep-both / reject table, and **two reconstruction gotchas that have each produced a wrong deploy decision**. That is the reason to invoke it rather than improvise a check.

- **Reconstruct, don't assert.** Every claim about a strategy's behaviour must come from a run made in this session — never from stored scores, a previous session, or this file.
- **Evaluation is read-only** and needs no confirmation. Deploy and retire need an explicit "yes" naming the sleeve.
- `causal_audit.py` **cannot answer deploy-or-not.** It takes `--sids` but iterates `status='paper_trading'` *before* filtering, so passing an undeployed candidate's id yields an empty run. It answers retire-or-keep for a live sleeve only.
- **Never quote a stale number.** Deployed risk, worst day, sleeve count and cluster caps all move whenever the book changes — recompute them (SKILL.md lists the commands) instead of carrying a value in.
- **Never pin an end date** for decay checks. `evaluate_strategy.FULL_END` was once hard-coded and silently scored later runs on stale data.

