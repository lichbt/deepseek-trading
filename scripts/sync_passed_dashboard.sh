#!/usr/bin/env bash
# Refresh the read-only book snapshot and live weights from ds81, then rebuild the
# passed-sleeves page from two sources: the research DB (recent/archived) and the
# book snapshot (deploy tab + the code for its own rows, which the research DB has
# pruned). The page needs no server: review marks live in the browser's localStorage.
# Usage: scripts/sync_passed_dashboard.sh [extra dashboard args, e.g. --open]
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p reports
SNAP=reports/book_snapshot.db
STATE=reports/book_state.json

scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/pipeline.db "$SNAP"
scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/portfolio_state.json "$STATE"
scp -q -o ClearAllForwardings=yes -o BatchMode=yes \
  ds81:/srv/ctrader/data/ctrader_cost_card.json reports/ctrader_cost_card.json 2>/dev/null || true

exec ./venv/bin/python scripts/passed_dashboard.py --book-db "$SNAP" --state "$STATE" "$@"
