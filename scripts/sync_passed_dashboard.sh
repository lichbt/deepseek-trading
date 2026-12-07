#!/usr/bin/env bash
# Refresh the read-only book snapshot from ds81, then rebuild the passed-sleeves
# page with three sources: research DB (recent/archived), book DB (deploy tab),
# and a full-history code DB (backtest curves for sleeves the research DB lacks).
# The page needs no server: review marks live in the browser's localStorage.
# Usage: scripts/sync_passed_dashboard.sh [extra dashboard args, e.g. --open]
set -euo pipefail
cd "$(dirname "$0")/.."
SNAP=reports/book_snapshot.db
# Full-history snapshot that still carries the deployed sleeves' code. It is the
# T3 worktree copy of the pre-2026-11-26 research DB; override with $CODE_DB.
CODE=${CODE_DB:-$HOME/.t3/worktrees/deepseek-oanda-trading/t3-a68de645-28d8c21891552830/pipeline.db}

scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/pipeline.db "$SNAP"

ARGS=(--book-db "$SNAP")
if [ -f "$CODE" ]; then
  ARGS+=(--code-db "$CODE")
else
  echo "warn: no code DB at $CODE — deploy rows will have no curve" >&2
fi
exec ./venv/bin/python scripts/passed_dashboard.py "${ARGS[@]}" "$@"
