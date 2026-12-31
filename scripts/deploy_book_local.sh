#!/usr/bin/env bash
# Ship a book change to the ds81 prop container (production since 2026-12-01).
#
#   ./scripts/deploy_book_local.sh --reason "retire gbpusd i3: ..." \
#       --db /tmp/deploy.db --state /tmp/portfolio_state.json
#
# The research DB stays wherever research runs (Mac); this host never rebuilds it.
# The artifacts to ship are the COMPACT DB + portfolio_state.json (weights), and
# /srv/ctrader/data/{pipeline.db,portfolio_state.json} ARE the book — the deploy
# replaces both and SIGHUPs the running runner to reload sleeves in place (same
# process, same broker session, no downtime). --state defaults to
# portfolio_state.json next to --db, else the repo copy.
#
# Fallback: if the live reload does not answer (old image without the handler,
# container stopped, or --no-restart), it falls back to stop -> replace -> start.
#
# state is NEVER touched: fix_runner_state.json keeps the pos_ids, so a reload or
# restart re-attaches to open positions instead of owning nothing.
#
#   --dry-run   print the plan, change nothing
#   --no-restart  replace the DB but leave the container down (manual bring-up)
set -euo pipefail

DATA=/srv/ctrader/data
COMPOSE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DOCKER="sg docker -c"          # btl is in the docker group, not an active session group
COMPOSE="docker compose --env-file /srv/ctrader/env"   # never let compose interpolate the repo's .env
LOG="$DATA/deploy_book_local.log"
DB=""
STATE=""
REASON=""
DRY=0
NORESTART=0

while [ $# -gt 0 ]; do
  case "$1" in
    --reason) REASON="${2:-}"; shift 2 ;;
    --db)     DB="${2:-}"; shift 2 ;;
    --state)  STATE="${2:-}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --no-restart) NORESTART=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[ -n "$REASON" ] || { echo "refusing: --reason is required" >&2; exit 2; }

# The daily pass fires at 01:15 UTC. Replacing the book under it changes sizing
# mid-pass and can strand a position the new book does not own.
H=$(date -u +%H); M=$(date -u +%M)
if [ "$H" = "01" ] && [ "$M" -ge 5 ] && [ "$M" -le 35 ] && [ "${FORCE:-0}" != "1" ]; then
  echo "refusing: inside the 01:05-01:35 UTC pass window (FORCE=1 overrides)" >&2
  exit 1
fi

[ -f "$DATA/pipeline.db" ] || { echo "refusing: $DATA/pipeline.db missing — volume not migrated" >&2; exit 1; }

if [ -n "$DB" ]; then
  [ -f "$DB" ] || { echo "refusing: --db $DB does not exist" >&2; exit 1; }
  if [ -z "$STATE" ] && [ -f "$(dirname "$DB")/portfolio_state.json" ]; then
    STATE="$(dirname "$DB")/portfolio_state.json"
  fi
  [ -n "$STATE" ] || STATE="$COMPOSE_DIR/portfolio_state.json"
  [ -f "$STATE" ] || { echo "refusing: state file $STATE does not exist (pass --state)" >&2; exit 1; }
#  shellcheck disable=SC2016
  N=$(python3 - "$DB" "$STATE" <<'PY'
import json, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
sids = [r[0] for r in c.execute("select id from strategies where status='paper_trading'")]
st = json.load(open(sys.argv[2]))
missing = sorted(set(sids) - set(st.get('weights', {})))
if missing:
    raise SystemExit(f"state {sys.argv[2]} has no weight for: {', '.join(missing)}")
print(len(sids))
PY
)
  [ "$N" -gt 0 ] || { echo "refusing: --db $DB has no paper_trading sleeves" >&2; exit 1; }
  echo "new book: $N paper_trading sleeves from $DB (weights: $STATE)"
else
  echo "no --db given: restarting on the DB already in $DATA (code-only change)"
fi

RUNNING=$($DOCKER "docker inspect -f '{{.State.Running}}' ctrader-runner" 2>/dev/null || echo false)
LIVE_RELOAD=0
if [ -n "$DB" ] && [ "$RUNNING" = "true" ] && [ "$NORESTART" != "1" ]; then
  LIVE_RELOAD=1
fi
if [ "$LIVE_RELOAD" = "1" ]; then
  echo "plan: replace $DATA/pipeline.db -> SIGHUP live reload -> verify"
else
  echo "plan: stop ctrader-runner -> replace $DATA/pipeline.db -> start -> verify"
fi
if [ "$DRY" = "1" ]; then echo "dry-run: nothing changed"; exit 0; fi

cd "$COMPOSE_DIR"
if [ "$LIVE_RELOAD" = "0" ]; then
  $DOCKER "$COMPOSE stop" >/dev/null
fi

if [ -n "$DB" ]; then
  # Record exact sleeve additions/removals BEFORE replacing pipeline.db so the
  # prop book equity page can mark and measure every composition change.
  python3 - "$DATA/pipeline.db" "$DB" "$DATA/book_changelog.json" "$REASON" <<'PY' || true
import json, os, sqlite3, sys
from datetime import datetime, timezone

old_db, new_db, out_path, reason = sys.argv[1:5]
def _sids(path):
    if not os.path.exists(path):
        return []
    con = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in con.execute(
            "SELECT id FROM strategies WHERE status='paper_trading'"))
    finally:
        con.close()

old_sids = set(_sids(old_db))
new_sids = set(_sids(new_db))
added = sorted(new_sids - old_sids)
removed = sorted(old_sids - new_sids)
if added or removed:
    now = datetime.now(timezone.utc)
    try:
        entries = json.load(open(out_path))
        if not isinstance(entries, list):
            entries = []
    except Exception:
        entries = []
    entries.append({
        "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": now.strftime("%Y-%m-%d"),
        "added": added,
        "removed": removed,
        "book_before": len(old_sids),
        "book_after": len(new_sids),
        "reason": reason,
    })
    tmp = out_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(entries, f, indent=2)
    os.replace(tmp, out_path)
PY
  cp "$DATA/pipeline.db" "$DATA/pipeline.db.prev"
  install -m 644 -o btl -g btl "$DB" "$DATA/pipeline.db"
  if [ -f "$DATA/portfolio_state.json" ]; then
    cp "$DATA/portfolio_state.json" "$DATA/portfolio_state.json.prev"
  fi
  install -m 644 -o btl -g btl "$STATE" "$DATA/portfolio_state.json"
fi

echo "$(date -u +%FT%TZ) $REASON | book=${N:-unchanged}" >> "$LOG"

if [ "$NORESTART" = "1" ]; then
  echo "container left DOWN (--no-restart). Bring up: cd $COMPOSE_DIR && sg docker -c 'docker compose --env-file /srv/ctrader/env up -d'"
  exit 0
fi

if [ "$LIVE_RELOAD" = "1" ]; then
  # Mark just before the signal: the reload log line must belong to THIS deploy.
  MARK=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
  # Signal the python runner directly: tini (init: true) does not forward SIGHUP.
  $DOCKER "docker exec ctrader-runner python -c \"import glob,os,signal;me=os.getpid();[os.kill(int(f.split('/')[2]),signal.SIGHUP) for f in glob.glob('/proc/[0-9]*/cmdline') if int(f.split('/')[2])!=me and 'fix_runner.py' in open(f,'rb').read().decode('utf8','ignore')]\"" >/dev/null
  for i in $(seq 1 100); do
    if $DOCKER "docker logs --since $MARK ctrader-runner" 2>&1 | grep -q 'reloaded [0-9]* cTrader-tradeable sleeves'; then break; fi
    sleep 0.1
  done
  if $DOCKER "docker logs --since $MARK ctrader-runner" 2>&1 | grep -q 'reloaded [0-9]* cTrader-tradeable sleeves'; then
    SINCE=$MARK
  else
    echo "live reload did not answer in 10s — falling back to restart" >&2
    $DOCKER "$COMPOSE stop" >/dev/null
    $DOCKER "$COMPOSE up -d" >/dev/null
    SINCE=$($DOCKER "docker inspect -f '{{.State.StartedAt}}' ctrader-runner")
  fi
else
  $DOCKER "$COMPOSE up -d" >/dev/null
  SINCE=$($DOCKER "docker inspect -f '{{.State.StartedAt}}' ctrader-runner")
fi

# Only this boot's/reload's log lines count: a restarted container keeps its old
# logs, and matching those would "verify" the previous book before the new one loaded.
for i in $(seq 1 300); do
  if $DOCKER "docker logs --since $SINCE ctrader-runner" 2>&1 | grep -qE '(re)?loaded [0-9]+ cTrader-tradeable sleeves'; then break; fi
  sleep 0.2
done
LOGS=$($DOCKER "docker logs --since $SINCE ctrader-runner" 2>&1)
printf '%s\n' "$LOGS" | grep -E '(re)?loaded .* sleeves|authenticated account|RUNNER_MODE|\[guard\] (ARMED|HALT)' | tail -6

LOADED=$(printf '%s\n' "$LOGS" | grep -oE '(re)?loaded [0-9]+' | tail -1 | grep -oE '[0-9]+')
# ps/pgrep are not in python:slim, so count via /proc — python is in the image.
# Skip the probe's own cmdline: its -c source names fix_runner.py, so a healthy
# deploy (one runner) would otherwise count 2 and fail verification.
PROCS=$($DOCKER "docker exec ctrader-runner python -c \"import glob,os;me=f'/proc/{os.getpid()}/cmdline';print(sum(f != me and 'fix_runner.py' in open(f,'rb').read().decode('utf8','ignore') for f in glob.glob('/proc/[0-9]*/cmdline')))\"" 2>/dev/null || echo '?')
echo "loaded=${LOADED:-?} book=${N:-unchanged} runner_procs=$PROCS"
[ "$PROCS" = "1" ] || { echo "VERIFY FAILED: expected exactly 1 fix_runner, got $PROCS" >&2; exit 1; }
if [ -n "$DB" ] && [ "$LOADED" != "$N" ]; then
  SKIP=$(printf '%s\n' "$LOGS" | grep -m1 'skipped' || true)
  if [ -n "$SKIP" ] && [ "${LOADED:-0}" -lt "$N" ]; then
    echo "note: $SKIP"
  else
    echo "VERIFY FAILED: log says $LOADED sleeves, book has $N and the log does not explain the gap" >&2
    exit 1
  fi
fi
echo "ok: book deployed. Pass still fires from host cron at 01:15 UTC unless you trigger it."
