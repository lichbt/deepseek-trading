#!/bin/sh
# ds81 supervisor for the hybrid validation worker (btl user, no sudo needed).
# Runs out of a dedicated non-git worker directory so ds81_research_sync.sh
# never dirties the /home/btl/deepseek-trading git checkout.
# Install in btl's crontab:
#   @reboot /home/btl/deepseek-trading-worker/scripts/ds81_research_worker.sh >> /home/btl/deepseek-trading-worker/.auto-research-logs/worker_loop.log 2>&1 &
WORKER_DIR="${DS81_WORKER_DIR:-/home/btl/deepseek-trading-worker}"
PYTHON="${RESEARCH_WORKER_PYTHON:-}"
if [ -z "$PYTHON" ]; then
  if [ -x "$WORKER_DIR/venv/bin/python" ]; then
    PYTHON="$WORKER_DIR/venv/bin/python"
  else
    PYTHON="/home/btl/deepseek-trading/venv/bin/python"
  fi
fi
if [ ! -x "$PYTHON" ]; then
  echo "ERROR: worker python not executable: $PYTHON" >&2
  exit 1
fi
mkdir -p "$WORKER_DIR/.auto-research-logs"
cd "$WORKER_DIR" || exit 1
exec flock -n .worker.lock sh -c '
  PY="$1"
  while true; do
    PYTHONUNBUFFERED=1 RESEARCH_WORKER_READONLY=1 nice -n 10 "$PY" -u scripts/research_worker.py >> .auto-research-logs/research_worker.log 2>&1
    sleep 5
  done
' _ "$PYTHON"
