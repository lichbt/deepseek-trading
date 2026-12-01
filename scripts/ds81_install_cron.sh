#!/usr/bin/env bash
# Install the ds81 cron jobs for the prop runner, the same way
# scripts/zeabur_interlock.sh cron-install did for the pod:
#
#   sudo ./scripts/ds81_install_cron.sh
#
# Two jobs:
#   1. pass trigger  — 15 * * * * , acts only in the 00:00 UTC hour
#   2. prop_health   — 7 */4 * * * , the 4-hourly heartbeat to Telegram
#
# ubuntu/debian cron has no CRON_TZ support, so cron fires HOURLY at :15 and the
# script acts only in the 00:00 UTC hour — correct whatever the host timezone is.
# 00:15 UTC (not 21:05) because the broker's index session is still open at 21:05
# in summer; see the comment block in zeabur_interlock.sh cron-install.
set -euo pipefail
D=/srv/ctrader/data
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/srv/ctrader/logs

cat > /usr/local/bin/trade_trigger.sh <<'EOF'
#!/bin/sh
# Fire the daily trading trigger in the 00:00 UTC hour. Installed by
# scripts/ds81_install_cron.sh — edit there, not here.
[ "$(date -u +%H)" = "00" ] || exit 0
D=/srv/ctrader/data
[ -d "$D" ] || { echo "trade_trigger: no $D" >&2; exit 1; }
touch "$D/trade_now"
EOF
chmod 755 /usr/local/bin/trade_trigger.sh

# --- 4-hourly heartbeat -----------------------------------------------------
# Telegram creds live in /srv/ctrader/health.env (TELEGRAM_BOT_TOKEN /
# TELEGRAM_CHAT_ID) so they are not in the repo and not in the runner container.
mkdir -p "$LOG"
cat > /usr/local/bin/prop_health.sh <<EOF
#!/bin/sh
cd "$REPO" || exit 1
[ -f /srv/ctrader/health.env ] && { set -a; . /srv/ctrader/health.env; set +a; }
exec ./venv/bin/python scripts/prop_health.py
EOF
chmod 755 /usr/local/bin/prop_health.sh

( crontab -l 2>/dev/null | grep -v 'trade_trigger\|trade_now\|prop_health' || true
  echo '15 * * * * /usr/local/bin/trade_trigger.sh'
  echo "7 */4 * * * /usr/local/bin/prop_health.sh >> $LOG/health.log 2>&1"
) | crontab -

echo "--- trigger script ---"; cat /usr/local/bin/trade_trigger.sh
echo "--- root crontab ---"; crontab -l
[ -f /srv/ctrader/health.env ] && echo "health.env: present" \
  || echo "health.env: MISSING — prop_health will run but cannot send (dry-run only)"
echo "--- host clock ---"; date -u '+UTC   %H:%M %Z'; date '+LOCAL %H:%M %Z'
