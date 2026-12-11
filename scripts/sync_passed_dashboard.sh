#!/usr/bin/env bash
# Refresh the read-only book snapshot from ds81, then rebuild the passed-sleeves
# page with three sources: research DB (recent/archived), book DB (deploy tab),
# and a full-history code DB (backtest curves for sleeves the research DB lacks).
# The page needs no server: review marks live in the browser's localStorage.
# Usage: scripts/sync_passed_dashboard.sh [extra dashboard args, e.g. --open]
set -euo pipefail
cd "$(dirname "$0")/.."
SNAP=reports/book_snapshot.db
# Full-history snapshot that still carries the deployed sleeves' code. Machines
# move and worktrees get renamed, so $CODE_DB wins, else the biggest copy found.
CODE=${CODE_DB:-$(ls -S "$HOME"/.t3/worktrees/deepseek-oanda-trading/*/pipeline.db 2>/dev/null | head -1 || true)}

scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/pipeline.db "$SNAP"

ARGS=(--book-db "$SNAP")
if [ -f "$CODE" ]; then
  ARGS+=(--code-db "$CODE")
else
  echo "warn: no code DB at $CODE — deploy rows will have no curve" >&2
fi
exec ./venv/bin/python scripts/passed_dashboard.py "${ARGS[@]}" "$@"
