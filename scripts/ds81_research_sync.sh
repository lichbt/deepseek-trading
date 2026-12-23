#!/bin/sh
# Push code/data snapshot from the Mac research repo to the ds81 validation
# worker. Worker does not write research state back; Mac remains DB owner.
# Run manually or schedule before the nightly research window.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Sync into a dedicated non-git worker dir on ds81 so rsync --delete never
# dirties ds81's /home/btl/deepseek-trading git checkout.
REMOTE="${DS81_WORKER_DIR:-/home/btl/deepseek-trading-worker}"
case "$REMOTE" in
  *[[:space:]\;\'\"\`\$\(\)]*)
    echo "ERROR: unsafe DS81_WORKER_DIR: $REMOTE" >&2
    exit 1
    ;;
esac
R="ssh -o ClearAllForwardings=yes -o BatchMode=yes"
$R ds81 "mkdir -p '$REMOTE/.cache/oanda' '$REMOTE/.auto-research-logs' '$REMOTE/scripts'"
rsync -az --delete \
  --exclude '.git/' --exclude 'venv/' --exclude '.cache/' \
  --exclude '.auto-research-logs/' --exclude '.auto-research-candidates/' \
  --exclude '.podwt/' --exclude '.ab_test/' --exclude '.claude/' \
  --exclude '*.db' --exclude '*.db-wal' --exclude '*.db-shm' --exclude '*.db-journal' \
  --exclude '.env' --exclude '.env.*' --exclude '*.log' \
  --exclude '__pycache__/' --exclude '*.pyc' --exclude '.worker.lock' \
  -e "$R" "$ROOT/" "ds81:$REMOTE/"
TMP_BASE="${TMPDIR:-/tmp}"
SNAP_DIR="$(mktemp -d "${TMP_BASE%/}/ds81_research_sync.XXXXXX")"
trap 'rm -rf "$SNAP_DIR"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for db in pipeline.db trials.db macro_data.db; do
  if [ -f "$ROOT/$db" ]; then
    if command -v sqlite3 >/dev/null 2>&1; then
      sqlite3 "$ROOT/$db" ".timeout 10000" ".backup \"$SNAP_DIR/$db\""
      rsync -az -e "$R" "$SNAP_DIR/$db" "ds81:$REMOTE/$db"
    else
      rsync -az -e "$R" "$ROOT/$db" "ds81:$REMOTE/$db"
    fi
  fi
done
rsync -az --exclude '*.tmp' -e "$R" "$ROOT/.cache/oanda/" "ds81:$REMOTE/.cache/oanda/"
# Restart ONLY the HTTP worker parent process (never the flock/sh supervisor,
# whose cmdline ends in `done`, and never an in-flight `--exec-one` child);
# ds81_research_worker.sh respawns it cleanly within ~5s.
$R ds81 "pkill -f 'scripts/research_worker\.py\$' || true"
echo "synced research code/data snapshot to ds81:$REMOTE (worker reloaded)"
