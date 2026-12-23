#!/bin/sh
# ds81 supervisor for the hybrid validation worker (btl user, no sudo needed).
# Install in btl's crontab:
#   @reboot /home/btl/deepseek-trading/scripts/ds81_research_worker.sh >> /home/btl/deepseek-trading/.auto-research-logs/worker_loop.log 2>&1 &
cd /home/btl/deepseek-trading || exit 1
mkdir -p .auto-research-logs
exec flock -n .worker.lock sh -c '
  while true; do
    PYTHONUNBUFFERED=1 RESEARCH_WORKER_READONLY=1 nice -n 10 ./venv/bin/python -u scripts/research_worker.py >> .auto-research-logs/research_worker.log 2>&1
    sleep 5
  done
'
