#!/bin/sh
# Push code/data snapshot from the Mac research repo to the ds81 validation
# worker. Worker does not write research state back; Mac remains DB owner.
# Run manually or schedule before the nightly research window.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE=/home/btl/deepseek-trading
R="ssh -o ClearAllForwardings=yes -o BatchMode=yes"
$R ds81 "mkdir -p $REMOTE/.cache/oanda $REMOTE/.auto-research-logs $REMOTE/scripts"
rsync -az --delete \
  --exclude '.git/' --exclude 'venv/' --exclude '.cache/' \
  --exclude '.auto-research-logs/' --exclude '.auto-research-candidates/' \
  --exclude '.podwt/' --exclude '.ab_test/' --exclude '.claude/' \
  --exclude '*.db' --exclude '.env' --exclude '.env.*' --exclude '*.log' \
  --exclude '__pycache__/' --exclude '*.pyc' --exclude '.worker.lock' \
  -e "$R" "$ROOT/" "ds81:$REMOTE/"
for db in pipeline.db trials.db macro_data.db; do
  [ -f "$ROOT/$db" ] && rsync -az -e "$R" "$ROOT/$db" "ds81:$REMOTE/$db"
done
rsync -az -e "$R" "$ROOT/.cache/oanda/" "ds81:$REMOTE/.cache/oanda/"
echo "synced research code/data snapshot to ds81:$REMOTE"
