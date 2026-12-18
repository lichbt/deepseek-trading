# deploy — activate, publish, retire

## Production since 2026-12-01: ds81 container, not Zeabur

The prop runner is a Docker container on ds81 (`/srv/ctrader`), not a Zeabur pod. Everything below
this section describes the Zeabur path — it is now the **rollback / standby** procedure, kept
because the interlock verbs (`status`, `state`, `trigger-status`, `halt-*`, `rescue`) still read the
only durable record of past Zeabur passes. Do not "deploy" by pushing to Zeabur while ds81 runs: the
push wakes a second runner on the same account.

Live path: build the compact DB (`scripts/build_deploy_db.py`), then

```bash
./scripts/deploy_book_local.sh --reason "..." --db /tmp/deploy.db --state /tmp/portfolio_state.json
```

It swaps `/srv/ctrader/data/pipeline.db` + `portfolio_state.json` (`--state` defaults to the file
next to `--db`, else the repo copy) and SIGHUPs the live runner (`fix_runner._apply_reload`), which
reloads sleeves and weights in place without restarting the container or re-authenticating; it
verifies `reloaded N sleeves` and one `fix_runner`. Falls back to stop/start if the reload does not
answer. Positions state is untouched. Passes still fire from the host cron at 00:15 UTC;
`deploy_book_local.sh` does not trigger one.

Cutover record: DB, `fix_runner_state.json`, `.ctrader_tokens.json`, `prop_guard_state_ctrader.json`,
`roll_flat_state.json`, `weekend_flat_state.json` and `last_pass.json` were copied from the Zeabur
PVC; env came from the deployment spec (saved as `/srv/ctrader/zeabur-deploy-20261201.json`). Zeabur
is at `replicas=0` with the `pods=0` quota in place.

## Deploy (start here — Zeabur standby path)

Book changes - retire, promote, weights - ship with ONE command, from the repo root:

```bash
./scripts/deploy_book.sh --reason "Retire gbpusd i3: MC improves worst day and maxDD in both windows"
```

Put the change in the working DB FIRST: `retire_strategy(id, reason)` to retire,
`start_incubation(id)` to bench a NEW sleeve on the paper book, `promote_sleeve(id)` / `start_live_trading(id)` for a prop promotion - then run it. The script:

1. refuses to start inside the 00:05-00:35 UTC pass window (`--force` overrides),
2. recomputes weights (`portfolio.py --write`) and builds the compact deploy DB,
3. commits on `feature/ctrader-adapter` inside `.podwt` (permanent gitignored worktree), staging
   the DB blob with `hash-object` + `update-index` - the 485 MB working DB cannot be committed by
   construction,
4. `interlock on` -> wait for 0 pods -> push -> poll the new image -> `reset-db` -> `off`,
5. fires one pass (`--no-trigger` stops before it) and verifies: no removed sleeve left in the pod
   `state`, loaded sleeve count equals the new book size, exactly one `fix_runner`,
6. releases the `pods=0` quota via trap if ANY step fails (a half-finished hand deploy otherwise
   leaves production DOWN with no alert), and appends a line to `.paper-trading-logs/deploy_book.log`.

`--dry-run` prints the whole plan and changes nothing. Never hand-run the sequence while the script
can do it - the manual steps in section B are the reference for when it fails.

Afterwards: `./scripts/zeabur_interlock.sh status` (1/1, one runner), `state` (no retired id),
`trigger-status` (receipt ok: true), `logs` (`loaded N cTrader-tradeable sleeves`).

Rollback: the previous book is one commit back in `.podwt` (`git -C .podwt log --oneline -3`), so
`git -C .podwt reset --hard <old>` then `./scripts/deploy_book.sh --reason "revert <what>"` puts it
back. A failed run loses nothing: the pod keeps trading the old book until `reset-db` runs.


**Requires an explicit "yes" naming the sleeve.** Never infer approval from a
positive evaluation.

## A. Activate on the paper book

The two books are addressed by DIFFERENT statuses, and that is the only separation
point (`run_paper_trading.sh:152-160`):

| status | book | consumer |
|---|---|---|
| `incubating` | local OANDA paper book, observe-only | `run_paper_trading.sh`, `incubation.py` |
| `paper_trading` | prop book (Zeabur pod) | `fix_runner.load_sleeves` |

`start_live_trading()` is therefore a PROP-book call: it skips incubation and puts the
sleeve on the pod. It does NOT put a sleeve on the paper book, and using it here puts
real capital behind a sleeve that has never been observed live.

```bash
source ~/.zshrc

# 1. DB only: status -> incubating, create live_status row
# An incubating sleeve trades the paper book only, is absent from
# portfolio_state.json, and cannot move live weights.
./venv/bin/python -c "import pipeline_utils as p; p.start_incubation('<id>')"

# 2. Restart the OANDA paper book - it freezes its sleeve list at process start
launchctl kickstart -k gui/$(id -u)/com.lich.papertrading

# 3. LATER, promotion only: incubating -> paper_trading, i.e. onto the prop pod.
#    Do this when incubation reports tracking (>=5 judged active days), then
#    section B, then recompute weights:
# ./venv/bin/python -c "import pipeline_utils as p; p.promote_sleeve('<id>')"
# bash run_portfolio.sh 2>&1 | tail -40
```

**The restart is mandatory on BOTH books, and not optional for a retirement either.**
`run_paper_trading.sh` queries `status='incubating'` once before spawning children,
and `fix_runner.py` calls `load_sleeves()` *outside* its `while` loop — so the prop
book's equivalent of a restart is rolling the Zeabur pod (section B). Until each is
restarted a new sleeve never trades and a retired one keeps trading — and a retired one
will re-enter on its next signal flip, silently undoing whatever flatten you just did.
Killing a single `live_test` child does nothing: `spawn_trader` restarts it after 30s.

Verify both took effect:

```bash
# OANDA: running loops must equal the active book.
# live_test.py is spawned TWICE per sleeve, so the process count is 2N.
ps -eo args | grep -c '[l]ive_test.py'
sqlite3 pipeline.db "select count(*) from strategies where status='incubating';"    # paper book
sqlite3 pipeline.db "select count(*) from strategies where status='paper_trading';"  # prop pod

# Do NOT count `awk '{print $NF}' | sort -u` — the LAST argument is the
# INSTRUMENT, not the sleeve id, so a healthy 25-sleeve book reads as 16 and
# looks like sleeves were silently dropped. Check specific sleeves by id:
ps -eo args | grep '[l]ive_test.py' | grep -c '<new_sleeve_id>'   # expect 2
ps -eo args | grep '[l]ive_test.py' | grep -c '<retired_sleeve_id>'  # expect 0

# FIX: sleeves=N in the log; N is LOWER by design — load_sleeves drops instruments
# cTrader doesn't carry (WHEAT_USD, and SOYBN_USD before it was retired)
./scripts/zeabur_interlock.sh logs | grep 'cTrader-tradeable' | tail -1
```

**Rolling the pod no longer starts the sleeve trading.** Until 2026-07-28 it did — a new
pod ran a full pass on boot (`first=True`), so a deploy activated the sleeve as a side
effect. Under `RUNNER_MODE=cron` the pod boots, loads the new book, and **waits**. The
sleeve does not trade until the next trigger.

So a deploy now has an explicit last step that did not exist before: either wait for the
00:15 UTC trigger (the cron fires hourly and its guard passes only in the 00:00 UTC
hour — see RUNNER_MODE=cron below), or fire `./scripts/zeabur_interlock.sh trigger` to activate it now. A
green deploy with the sleeve in `logs` is **not** evidence it is trading — check
`trigger-status` for a receipt.

`run_portfolio.sh` sources `~/.zshrc` itself and runs `portfolio.py --write`. It
sources creds deliberately — without them a cold-cache run drops H4/H1 sleeves and
writes a *partial* `portfolio_state.json`. Check its output for dropped sleeves.

**Read the resulting `weight_scale`** in that output. `weight_scale = own_weight ×
n_strategies`; 1.0 = normal 0.5%-per-trade. Then:

- **Deploying small?** Add the sleeve to `portfolio.CONVICTION` (`sid` → multiplier,
  default 1.0) *before* step 3. It multiplies the inverse-vol weight and persists
  across rebalances.
- **Counter-intuitive:** a *low-vol* sleeve is *over*-weighted by inverse-vol, so it
  needs a *smaller* multiplier. Two sleeves at the same conviction land at different
  weight_scales purely from their vol. Set the multiplier by iterating on the
  observed weight_scale, not by picking a number that looks right.

Then confirm the book's magnitude didn't shift (see SKILL.md — cluster caps don't
renormalise), and re-run montecarlo mode plus `stress_book.py`.

The new sleeve incubates for ≥5 active days before it counts.

### Carry scope — decide it BEFORE the push, not after

A new sleeve's instrument may need adding to the pod's carry scopes. Read the live
ones; never assume them:

```bash
./scripts/zeabur_interlock.sh risk | grep -E 'ROLL_FLAT|WEEKEND_FLAT'
```

These are pod env vars, so they apply **only on a real build, and only a file change
triggers a build** (section B). Setting one *after* the deploy push costs a second
build and leaves the sleeve paying full carry in between.

Which scope, if any:

- **Screen on realised carry, not on the ratio.** Carry ÷ round-trip is a
  *per-unit-held* quantity and says nothing about how much is actually held. Measured
  2026-08-14: SPX500 scored 1.82× and its entire carry bill over 31 months was **$34** —
  moving it to daily roll-flat saved $19 of swap and paid $156 more spread. Weight the
  ratio by the instrument's own `swap` line in the `per instrument` table of a
  `scripts/risk_model_sim.py --charge-swap --charge-spread` run before believing it.
- **Most instruments belong in NO scope, and that is settled.** As of 2026-08-14 the
  search is closed: BTC/ETH (they trade Sat/Sun, so a weekend flat forgoes real
  exposure, −4.4pp / −1.6pp of return) and all eight FX pairs (0.18pp of drawdown per
  pp of return given up, against the 2.2pp/pp the deployed weekend leg delivers) were
  measured and rejected. Do not re-propose either without new data.
- **Energy is the exception, and both energy instruments are traps — in opposite ways.**
  - **`WTICO_USD` — the carry is enormous and we know it.** The only instrument that
    accrues seven days a week *and* takes the Friday triple: 0.855%/day, **312%/yr of
    notional**, r_day 7.85×, second only to NAS100. No WTI sleeve since 2026-08-05, so
    it sits in no scope today and is absent from every current cost table. **Any WTI
    deploy must add it to `ROLL_FLAT_INSTRUMENTS` in the same change**, or it silently
    reinstates the largest carry line in this repo's history.
  - **`NATGAS_USD` — costed since 2026-08-14, and it was charged ZERO before that.**
    It was in no swap table at all, so `swap_charge()` returned **0.0** and every gas
    backtest was carry-free by omission rather than by measurement. It now carries a
    **derived** rate, −0.0052/unit/day (≈63%/yr at $3, third-worst in the book), taken
    from the broker's published card via `swapLong / 10**pipPosition` — see the note
    above `SWAP_PER_UNIT_DAY`. Derived, not measured: no gas position has ever been held
    on this account, so confirming it against a real accrual is still worth doing before
    a deploy, and is cheap (min lot ≈ 100 units ≈ $300 notional, then
    `scripts/swap_log.py --report`).
    **Its scope answer is NEITHER**, and for a reason the WTI case does not share: gas
    has the widest round trip in the book at **0.393% of notional** (WTI 0.109%, NAS100
    0.0067%), so despite the large carry it screens r_day **0.44** and r_wknd **1.32** —
    daily roll-flat loses outright and the weekend leg is too thin to be worth a scope
    entry. Do not assume "energy → roll-flat" from the WTI row.
    Unlike `WHEAT_USD`, which is also unroutable so its costing gap can never bite,
    **NGAS is routable** (symbol_id 132 `NGAS`, min_volume 10000), the generator has
    produced 2,876 gas candidates, and `natgasusd_auto_20260714_080248_i1` already
    reached the book and was retired — this was a reachable hole, not a hypothetical.

**Never arm a scope and size up in one edit.** See
`.scratch/carry-policy/deploy-ordering.md`: the positions a policy will act on are
already open when it is armed, so the book runs the *unhedged* curve at the *new*
sizing until the leg first fires — hours for roll-flat, up to a week for weekend-flat.
That transition is a configuration neither measured endpoint describes, and on
2026-08-11 it would have run at 0.99× of the wall. Arm it, watch it fire once in
production, then size.

## B. Publish to Zeabur (cTrader runtime)

The local `pipeline.db` is ~273 MB; the deployed one is ~170 KB. **The working DB is
never committed and never modified** — build a compact copy in a temp file and stage
*that blob* directly into the index.

### One command instead of ten: `scripts/deploy_book.sh`

`scripts/deploy_book.sh --reason "Retire gbpusd i3"` runs the whole sequence below
with the two silent failure modes closed: it prints every command as it runs; the
deploy DB blob is only ever staged via `hash-object` / `update-index`, so the 485 MB
working DB cannot be committed (that landed in a commit on 2026-08-05); and a trap
releases the `pods=0` quota on ANY failure, because a half-finished hand deploy
otherwise leaves production DOWN with no alert.

It also refuses to start inside the 00:05-00:35 UTC pass window, verifies afterwards
that no removed sleeve is still in the pod state and that the loaded sleeve count
matches the new book, and appends one line per deploy to
`.paper-trading-logs/deploy_book.log`. Flags: `--dry-run` prints the plan and changes
nothing, `--no-trigger` stops before the trading pass, `--force` overrides the window
guard.

It commits in `.podwt` (a permanent, gitignored worktree of `feature/ctrader-adapter`),
so the research branch and the deployed branch are both checked out and visible:
`git -C .podwt log --oneline -3`, `git -C .podwt diff HEAD -- portfolio_state.json`.
The manual steps below remain the reference for what it does and for when it fails.

```bash
# 1. Build the compact DB (paper_trading rows only) into a TEMP path
./venv/bin/python scripts/build_deploy_db.py --out /tmp/deploy.db

# 2. Stage the blob without touching the working file
BLOB=$(git hash-object -w /tmp/deploy.db)
git update-index --cacheinfo 100644,"$BLOB",pipeline.db

# 3. Sanity-check: index holds the small DB, worktree still has the big one
git cat-file -s "$BLOB"      # expect ~170 KB, NOT 273 MB
ls -lh pipeline.db           # expect 273 MB, unchanged
```

Then commit **only** these paths — never `git add -A`, never `git commit -a`:

- `pipeline.db` (the staged compact blob)
- `portfolio_state.json`
- `portfolio.py` — **only if** a `CONVICTION` multiplier changed

```bash
# NO PATHSPEC. `git commit -- pipeline.db` re-stages pipeline.db FROM THE WORKING
# TREE, silently discarding the update-index blob above and committing the 331 MB
# research DB. This runbook told you to pass the pathspec until 2026-08-05, when
# it did exactly that on the wticousd_i13 retirement (caught by `show --stat`:
# "Bin 229376 -> 346976256 bytes", recovered with reset --soft + re-stage).
# Stage everything you want first, then commit with no paths at all.
git add portfolio_state.json          # and portfolio.py only if CONVICTION changed
git diff --cached --stat              # MUST read ~220 KB for pipeline.db
git commit -m "Deploy <instrument> <id> to the FIX book"
git show --stat HEAD                  # confirm again BEFORE pushing
git push origin feature/ctrader-adapter
```

**Check the size in `git show --stat` before pushing, every time.** It is the only
step that distinguishes a 220 KB deploy DB from the 331 MB working one, and the
failure is silent — the commit succeeds either way.

### Zeabur IS production for the prop book (since the 2026-07-27 cutover)

`service-6a602739536b84a1337cc4bc` (ns `environment-6a602193b0b7a4abeb4e6dca`) runs the
prop book with `VENUE=ctrader` — execution over the cTrader Open API, not FIX. The Mac
runs the OANDA paper book and research only; `com.lich.fixtrading` is disabled at
`~/Library/LaunchAgents/com.lich.fixtrading.plist.disabled` (renamed, not deleted, so it
can be restored). Rename it back ONLY after scaling Zeabur to 0.

**Always drive the deployment through `./scripts/zeabur_interlock.sh`** —
`status | on | off | volume | reset-db | reset-volume | image | logs | nudge | up`.

### No pty? The script falls back by itself

`remote()` was expect-only, and expect needs a pty — in a sandboxed shell it dies
(`script: openpty: Operation not permitted`, expect: "The system has no more ptys")
with a Tcl traceback that reads like a Zeabur outage, and every verb is dead.
It now probes a real `pty.openpty()` first and, when that fails, runs the SAME
command strings through `scripts/pod_remote.py` (paramiko, credentials from `.env`,
never from argv). Verified end-to-end 2026-09-25 on the gbpusd i3 retirement: `on` ->
push -> `image` -> `reset-db` -> `off` -> `trigger` -> `state` / `logs`, no pty
anywhere. Never hand-write the kubectl strings: the verbs carry the quota name, the
PVC find under /var/lib/rancher and the fix_runner probe, and a paraphrase is how
the 2026-07-27 double-runner happened.

**ONE `fix_runner` PER ACCOUNT. This is an invariant, not a preference.** Both hosts
use the same `FIX_LOGIN`, so both trade the *same* The5ers account with separate state
files and no visibility of each other. On 2026-07-27 both were live: Zeabur closed
EURUSD 4313908 and HK33 4313909 while the Mac still owned them, and both claimed
DAX40 4313912 and EURGBP 4313914. Two runners double the effective size on a book whose
worst historical day is −2.79% against a 3% daily wall. Before scaling Zeabur up, stop
`com.lich.fixtrading` on the Mac — and vice versa.

**A plain push overlaps two runners.** With `replicas=1` the default RollingUpdate
starts the new pod BEFORE terminating the old one, so both trade the account for the
overlap. Always: `interlock on` -> confirm **0 pods** -> push -> `interlock off`.
Verified repeatedly on 2026-07-27: the push itself resets `spec.replicas` to 1, and only
the `pods=0` ResourceQuota holds it down.

**`git push` to this branch is a TRADING ACTION while Zeabur is up.** Zeabur
auto-deploys the branch; each deploy creates a new pod; `fix_runner` runs a full
trading pass on startup. Four pushes on 2026-07-27 were four live trading passes.
If the deployment is ever scaled back up, treat every push as an order-placing event
and time it accordingly.

### Dashboard env vars apply only on a REAL build

The pod env is a hand-maintained list in the Zeabur dashboard, and Zeabur injects it into
the Deployment manifest only when its control plane applies the manifest — i.e. on a
deploy. Two consequences, both verified 2026-07-28:

- **`nudge` does not pick up a new variable.** A rollout restart reuses the existing spec.
- **An empty commit does not either.** Zeabur skips a push with no tree change: two
  `--allow-empty` pushes produced no new ReplicaSet (newest stayed `5c47f6c998`) and no
  new image tag. To force a build, change a file.

So the order for anything env-gated is: **add the variable first, then push a real change.**
Adding it after the build means the running pod does not have it, silently. Check with
`./scripts/zeabur_interlock.sh env` (names only) BEFORE releasing the interlock — the
build applies the manifest while the quota still holds pods at 0, so there is a window
to verify before anything trades.

### Sizing knobs are `kubectl set env` — and a rollout can revert them

Magnitude is `BASE_RISK × BOOK_SCALE` (`fix_runner.py:51`, `:69-70`; the pod prints
`RISK/trade=… x BOOK_SCALE … = EFFECTIVE …` on startup). Both are set by hand with
`kubectl set env` on the Deployment, so they are **not** in the Zeabur dashboard and
**not** in `.env` (the pod's own hint to "set BASE_RISK / BOOK_SCALE in .env" is wrong
for the pod; `.env` is vestigial for prop sizing). Current pair:
`BASE_RISK=0.0145`, `BOOK_SCALE=0.9511` — the latter set 2026-10-12 to hold magnitude
after the hk33hkd_i26 retire raised deployed risk 0.4524 -> 0.4756 (n 21 -> 20 raises
`cap_frac` 3/n, so retiring *inflates* the survivors).

A rollout reconciles the spec back to the dashboard value, so a plain deploy can
silently halve the book (`BASE_RISK -> 0.007`) or grow it ~5% (`BOOK_SCALE -> 1.0`).
Check by hand:

```bash
./scripts/zeabur_interlock.sh risk | grep -E 'BASE_RISK|BOOK_SCALE'
```

`scripts/deploy_book.sh` now snapshots both around the push and FAILS the run if either
changed across it, recording `sizing_ok=` in `.paper-trading-logs/deploy_book.log`.

**Env-only change (no push, no book change) — order matters:**

```bash
./scripts/zeabur_interlock.sh on            # then CONFIRM 0 pods and 0 fix_runner procs
./venv/bin/python scripts/pod_remote.py "sudo -n k3s kubectl set env deployment/<DEPLOY> -n <NS> BOOK_SCALE=0.9511"
./scripts/zeabur_interlock.sh off           # deletes the quota AND scales back to 1 replica
./scripts/zeabur_interlock.sh trigger && ./scripts/zeabur_interlock.sh trigger-status
```

`<DEPLOY>`/`<NS>` are the constants at the top of `scripts/zeabur_interlock.sh`.
**`interlock off` is what resumes trading**: it deletes the `pods=0` quota and scales the
deployment back to 1 replica. It did not always — the quota only ever *gated* pods, and
the deploy path's push resetting `spec.replicas=1` was an accident of the push, not of
`off`. On 2026-10-12 an env-only change (no push) therefore ran at **0 pods for ~40
minutes**: no entries, no per-pass software-stop evaluation, guard sampling paused; the
open positions kept their broker-attached `stopLoss`, so nothing was unprotected, but
nothing was managed either — and no check reported it. `off` now scales explicitly
(idempotent: scaling to the current count is a no-op, not a rollout), so if a release
ever leaves `spec.replicas=0` again, that is a bug in `off`, not a step to remember.
Confirm anyway: `FIX_RUNNER_PROCS=1` plus a fresh `ok:true` receipt.

### RUNNER_MODE=cron — trigger-driven scheduling

`RUNNER_MODE=cron` removes both ways `fix_runner` starts a pass by itself (the `first=True`
boot pass and the `--at` schedule), so **a redeploy stops being a trading action**. The
runner then waits on `/data/trade_now`; host cron fires hourly at :15 and only the
00:00 UTC hour passes the script's guard, so the file lands at 00:15 UTC.

```bash
./scripts/zeabur_interlock.sh cron-install    # install the daily trigger (root crontab)
./scripts/zeabur_interlock.sh cron-show       # host clock + installed crontab
./scripts/zeabur_interlock.sh trigger         # ask for ONE pass — a TRADING ACTION
./scripts/zeabur_interlock.sh trigger-status  # unconsumed trigger? last pass receipt?
```

Two things that make this safe rather than merely simpler:

- **One process stays the only state writer.** State is loaded once at startup and written
  back, so `kubectl exec`-ing a second `fix_runner` would clobber the resident's view and
  lose a `pos_id`. Cron writes a *file*; it never runs Python.
- **The trigger is consumed before the pass runs**, so a pass that dies halfway cannot
  re-fire and re-enter the book. A finished pass writes `/data/last_pass.json` — pod logs
  retain only ~3h, so without that receipt "never ran" and "ran and failed" look identical.

An **unconsumed `trade_now`** is the alarm: it means the runner is dead or wedged. That is
the failure mode to watch, because with no internal schedule a dead runner is silent.

The host cron is deliberately **hourly with a UTC guard inside the script**, not a `21:05`
schedule: this cron (`3.0pl1-184ubuntu2`) has no `CRON_TZ` support and the host runs +08,
so a bare `5 21 * * *` would fire eight hours early into a bar that has not closed.

Rollback is unsetting `RUNNER_MODE` and rolling the pod — never a code revert.

### The volume never updates from the image

```sh
if [ ! -f /data/pipeline.db ]; then cp /app/pipeline.db /data/pipeline.db; fi
ln -sf /data/pipeline.db /app/pipeline.db
```

The copy happens **only when the file is absent**, then the image's copy is symlinked
over. So a redeploy can never refresh the book — the volume kept a 30-sleeve DB from
07-25 through every push. A green build is not evidence; confirm the sleeve id in the
**runtime** logs.

To actually refresh it, delete the volume file (the entrypoint then seeds from the
image, guaranteeing it matches the deployed commit) — with the deployment at 0:

```bash
./scripts/zeabur_interlock.sh reset-db      # deploying/retiring a sleeve — USE THIS
./scripts/zeabur_interlock.sh reset-volume  # ONLY when the account is FLAT
```

**`reset-db` vs `reset-volume` is the difference between a clean deploy and duplicating
the book.** `reset-db` deletes only `pipeline.db`, leaving `fix_runner_state.json` in
place so the pod still knows which positions it owns. `reset-volume` deletes both — it
was correct for the cutover, when the account had been flattened first, and is WRONG
during a normal sleeve deploy: a pod that forgets its positions re-enters every sleeve
and doubles the book, which is the 2026-07-27 failure.

`fix_runner_state.json` is untracked as of `ca3179c` and the entrypoint writes `{}` —
a fresh volume owns nothing and learns positions from the broker's first reconcile.
It must never be committed again: a close aimed at a dead PosID is **not rejected over
FIX**, it opens the opposite position, so inherited state places real orders.

`scripts/build_deploy_db.py --no-units` omits `sleeve_units`, which is the right
default for the deployment DB: the image only ever seeds an empty volume, and shipping
local OANDA units onto one makes the runtime believe it owns positions it doesn't.

## C. Retire

```bash
./venv/bin/python -c "import pipeline_utils as p; p.retire_strategy('<id>', reason='<why>')"
```

`retire_strategy(strategy_id, reason='manual_retirement', flatten=True, force=False)`.

**Leave `flatten=True`.** Retiring stops the sleeve's `live_test` process, so any
position it still owns becomes **unmanaged and unstopped** — under netting the broker
holds no stop, because the stop is evaluated per-bar inside that loop. The function
flattens first and **raises on `MARKET_HALTED`**; let it. A still-running sleeve is
strictly safer than a stranded one.

`force=True` retires anyway and records the residual in `status_history`. Use it only
when the user explicitly accepts an unmanaged position, and tell them that's what
they're accepting.

Retiring a sleeve that is genuinely **flat** needs no close — but verify flatness
against `sleeve_units`, don't assume it.

A `MARKET_HALTED` abort leaves **no record of intent** — `retire_strategy` raises
before touching the DB, so there is no pending flag and no `status_history` row. On
2026-07-25 three retirements aborted this way and were still trading two days later.
If it aborts, retry when the session reopens; don't assume it will happen on its own.

After retiring, **restart the paper book (A.2) and roll the Zeabur pod (B)** or the
sleeve keeps trading and re-enters on its next flip. The prop side then cleans itself
up: once the sleeve leaves the book, `sweep_orphans` cancels its stop and closes the
cTrader position on the next pass — now a `ProtoOACancelOrderReq`/`ProtoOAClosePositionReq`
pair rather than FIX orders. The OANDA side was already flattened by `retire_strategy`.

Then re-run A.3 (weights), the deployed-risk check, and montecarlo — removing a sleeve
**inflates** every remaining position when a cluster cap binds.

Stranded units from earlier failures: `flatten_orphans.py` (OANDA only — it flattens
via the OANDA REST endpoint and reads `sleeve_units`; the FIX book has its own
in-process `sweep_orphans`).

## D. Venue / host migration

A sleeve deploy changes the book. A **migration** changes where orders go or which host
sends them, and it has a different failure mode: two runners on one account, or a book
whose positions nobody owns. This is the sequence that worked on 2026-07-27 moving the
prop book from FIX-on-the-Mac to cTrader-on-Zeabur. Follow it in order; each step exists
because skipping it broke something.

1. **Prove the new venue end to end BEFORE touching the book.** Auth, reconcile, and a
   full order round trip at minimum size on a symbol no sleeve holds — open with the
   stop attached, read it back, close by id, confirm the existing book is untouched.
   Isolated order tests are safe alongside a live runner: `find_orphans` iterates the
   runner's own state file, not the broker book, so a position it never opened is
   invisible to the sweep. Unit tests cannot substitute — they mock the adapter, which
   is exactly where wire-format bugs live.

2. **Flatten first.** Cancel each resting stop, verify the cancel, THEN close by id —
   and abort that sleeve if the cancel is unconfirmed, because a stop outliving its
   position fires as a naked entry. A flat account means the new host's empty state is
   simply correct, instead of a transfer of live broker state that has to be trusted.

3. **Stop the old host and make it stay stopped.** `launchctl unload`, not `stop` — a
   stopped job respawns. Then rename the plist to `.plist.disabled`, or a reboot brings
   it back and you have two runners. Confirm `pgrep -f fix_runner.py` returns 0.

4. **Push behind the interlock.** `./scripts/zeabur_interlock.sh on`, confirm **0 pods**,
   then push. The image builds but cannot trade. Confirm the build actually landed with
   `image` — until it finishes the Deployment still points at the PREVIOUS image, which
   may predate the venue flag and would boot the old path with the old book.

5. **Wipe the volume — both files, because the account is flat.**
   `./scripts/zeabur_interlock.sh reset-volume`. This is the ONE case where wiping
   state is right; during a sleeve deploy use `reset-db`.

6. **Release**, then verify from the BROKER, not the log: expected position count,
   every position carrying a `stopLoss`, and zero standalone stop orders.

7. **Restart once more and re-verify.** The second boot is the real test — it proves
   state persisted and the pod recognises its own positions instead of re-entering.
   `broker_positions=N` with no OPEN lines is the pass condition; if it re-opens, re-arm
   the interlock immediately.

**Rollback** is unsetting `VENUE` (default `fix`) and rolling the pod — never a code
revert. Keep the old venue's adapter importable for exactly this reason.

## Post-deploy checklist

1. `run_portfolio.sh` — no sleeves silently dropped
2. deployed risk re-checked — the weight sum in `portfolio_state.json`, before vs after.
   A retire/removal RAISES it (`cap_frac = 3/n`), so if it moved, rescale with pod
   `BOOK_SCALE` to hold magnitude; there is no `.env` value left to check (pod
   `BASE_RISK` has been 0.0145 since 2026-10-06, not 0.005)
2b. **the two pod sizing knobs survived the rollout** —
   `./scripts/zeabur_interlock.sh risk | grep -E 'BASE_RISK|BOOK_SCALE'` reads
   `0.0145` / `0.9511`, and the log's own
   `RISK/trade=… x BOOK_SCALE … = EFFECTIVE …` line agrees. `deploy_book.sh` now
   snapshots both around the push and fails the run on drift; the knobs are
   `kubectl set env` only, so a rollout can revert them (see "Sizing knobs" above).
2c. **carry scope decided before the push** (A) — `interlock risk` read, not assumed;
   the instrument screened on its *realised* swap line, not on the ratio alone; and
   `WTICO_USD` in `ROLL_FLAT_INSTRUMENTS` if a WTI sleeve is going live. A `NATGAS_USD`
   sleeve does not go live at all until its swap is measured — `swap_charge()` returns
   0.0 for it, so its backtest is carry-free by omission. No scope change shipped in the
   same edit as a sizing change.
3. `stress_book.py` — alignment and worst book-day not materially worse
4. montecarlo real-sized path — worst day still clear of −3%
5. **paper book restarted** and verified against the book (A.2); **Zeabur pod rolled**
   via `interlock on -> push -> reset-db -> off`, and `logs` shows the new sleeve count
5b. **the sleeve has actually TRADED.** Under `RUNNER_MODE=cron` the roll does not start
   it — `trigger-status` must show a receipt dated after the deploy, or the sleeve is
   loaded and idle. This step replaces the boot pass that used to activate it implicitly.
6. **exactly one `fix_runner` is live** for the account — `./scripts/zeabur_interlock.sh
   status` shows 1 pod and `fix_runner procs 1`, AND `pgrep -f fix_runner.py` on the Mac
   returns **0**. The Mac's launchd job must stay `.plist.disabled`.
7. **state matches the broker**: `pos_id` count in `fix_runner_state.json` equals
   `broker_positions=N` in the log, and every entry maps to a real position
8. **every open position carries a broker-side SL** — reconcile shows `stopLoss` set and
   **zero standalone stop orders**. Over cTrader the stop is attached at entry
   (`stop@broker OK` in the log); a position with `sl=None` means the attach failed and
   the sleeve is software-stopped only.

   ```bash
   ./venv/bin/python -c "import json;s=json.load(open('fix_runner_state.json'));\
   print(sum(1 for v in s.values() if isinstance(v,dict) and v.get('pos_id')))"
   grep 'broker_positions' .fix-logs/fix.log | tail -1
   ```

   A mismatch means a position nobody owns. **Never repair state from a count** —
   read the actual PosIDs from the cTrader UI or the broker snapshot. A state entry
   written on a guess produces a real order: on 2026-07-27 restoring one from an
   inferred count turned a closed 0.05 AUS200 long into a live 0.10 short.
8. no naked pending stops — every resting stop order maps to an open position
9. `git show --stat HEAD` — exactly the allowed paths, `pipeline.db` ~170 KB
