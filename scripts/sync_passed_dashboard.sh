#!/usr/bin/env bash
# Refresh the read-only book snapshot and live weights from ds81, then rebuild the
# passed-sleeves page from two sources: the research DB (recent/archived) and the
# book snapshot (deploy tab + the code for its own rows, which the research DB has
# pruned). The page needs no server: review marks live in the browser's localStorage.
# Usage: scripts/sync_passed_dashboard.sh [extra dashboard args, e.g. --open]
set -euo pipefail
cd "$(dirname "$0")/.."
SNAP=reports/book_snapshot.db

scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/pipeline.db "$SNAP"
scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/portfolio_state.json portfolio_state.json

exec ./venv/bin/python scripts/passed_dashboard.py --book-db "$SNAP" "$@"
