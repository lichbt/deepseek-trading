#!/usr/bin/env bash
# Ship a book change to the ds81 prop container (production since 2026-12-01).
#
#   ./scripts/deploy_book_local.sh --reason "retire gbpusd i3: ..." \
#       --db /tmp/deploy.db            # compact DB from scripts/build_deploy_db.py
#
# The research DB stays wherever research runs (Mac); this host never rebuilds it.
# The artifact to ship is the COMPACT DB, and /srv/ctrader/data/pipeline.db IS the
# book — so the deploy is: stop container, replace the file, start, verify.
#
# Why stop the container first: the runner opens /data/pipeline.db at boot and
# loads its sleeves ONCE (fix_runner.load_sleeves runs outside the wait loop). A
# file replaced under a live process leaves the runner on the OLD inode, trading
# a book nobody can see in the new file. Restart is the only thing that re-reads.
#
# state is NEVER touched: fix_runner_state.json keeps the pos_ids, so a restart
# re-attaches to open positions instead of owning nothing.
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
REASON=""
DRY=0
NORESTART=0

while [ $# -gt 0 ]; do
  case "$1" in
    --reason) REASON="${2:-}"; shift 2 ;;
    --db)     DB="${2:-}"; shift 2 ;;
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
#  shellcheck disable=SC2016
  N=$(python3 - "$DB" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
print(c.execute("select count(*) from strategies where status='paper_trading'").fetchone()[0])
PY
)
  [ "$N" -gt 0 ] || { echo "refusing: --db $DB has no paper_trading sleeves" >&2; exit 1; }
  echo "new book: $N paper_trading sleeves from $DB"
else
  echo "no --db given: restarting on the DB already in $DATA (code-only change)"
fi

echo "plan: stop ctrader-runner -> replace $DATA/pipeline.db -> start -> verify"
if [ "$DRY" = "1" ]; then echo "dry-run: nothing changed"; exit 0; fi

cd "$COMPOSE_DIR"
$DOCKER "$COMPOSE stop" >/dev/null

if [ -n "$DB" ]; then
  cp "$DATA/pipeline.db" "$DATA/pipeline.db.prev"
  install -m 644 -o btl -g btl "$DB" "$DATA/pipeline.db"
fi

echo "$(date -u +%FT%TZ) $REASON | book=${N:-unchanged}" >> "$LOG"

if [ "$NORESTART" = "1" ]; then
  echo "container left DOWN (--no-restart). Bring up: cd $COMPOSE_DIR && sg docker -c 'docker compose --env-file /srv/ctrader/env up -d'"
  exit 0
fi

$DOCKER "$COMPOSE up -d" >/dev/null

# Verify from the log, not from `up` exiting 0: the runner prints the loaded book
# count at boot, and that number is the only proof the NEW book is what trades.
for i in $(seq 1 30); do
  if $DOCKER "docker logs ctrader-runner" 2>&1 | grep -q 'loaded .* sleeves'; then break; fi
  sleep 2
done
$DOCKER "docker logs --tail 200 ctrader-runner" 2>&1 | grep -E 'loaded .* sleeves|authenticated account|RUNNER_MODE|\[guard\] (ARMED|HALT)' | tail -6

LOADED=$($DOCKER "docker logs --tail 200 ctrader-runner" 2>&1 | grep -oE 'loaded [0-9]+' | tail -1 | grep -oE '[0-9]+')
# ps/pgrep are not in python:slim, so count via /proc — python is in the image.
# Skip the probe's own cmdline: its -c source names fix_runner.py, so a healthy
# deploy (one runner) would otherwise count 2 and fail verification.
PROCS=$($DOCKER "docker exec ctrader-runner python -c \"import glob,os;me=f'/proc/{os.getpid()}/cmdline';print(sum(f != me and 'fix_runner.py' in open(f,'rb').read().decode('utf8','ignore') for f in glob.glob('/proc/[0-9]*/cmdline')))\"" 2>/dev/null || echo '?')
echo "loaded=${LOADED:-?} book=${N:-unchanged} runner_procs=$PROCS"
[ "$PROCS" = "1" ] || { echo "VERIFY FAILED: expected exactly 1 fix_runner, got $PROCS" >&2; exit 1; }
if [ -n "$DB" ] && [ "$LOADED" != "$N" ]; then
  SKIP=$($DOCKER "docker logs --tail 200 ctrader-runner" 2>&1 | grep -m1 'skipped' || true)
  if [ -n "$SKIP" ] && [ "${LOADED:-0}" -lt "$N" ]; then
    echo "note: $SKIP"
  else
    echo "VERIFY FAILED: log says $LOADED sleeves, book has $N and the log does not explain the gap" >&2
    exit 1
  fi
fi
echo "ok: book deployed. Pass still fires from host cron at 01:15 UTC unless you trigger it."
