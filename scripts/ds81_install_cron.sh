#!/usr/bin/env bash
# Install the daily pass trigger for the ds81 prop runner, the same way
# scripts/zeabur_interlock.sh cron-install did for the pod:
#
#   ./scripts/ds81_install_cron.sh
#
# ubuntu/debian cron has no CRON_TZ support, so cron fires HOURLY at :15 and the
# script acts only in the 00:00 UTC hour — correct whatever the host timezone is.
# 00:15 UTC (not 21:05) because the broker's index session is still open at 21:05
# in summer; see the comment block in zeabur_interlock.sh cron-install.
set -euo pipefail
D=/srv/ctrader/data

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

( crontab -l 2>/dev/null | grep -v 'trade_trigger\|trade_now' || true
  echo '15 * * * * /usr/local/bin/trade_trigger.sh'
) | crontab -

echo "--- trigger script ---"; cat /usr/local/bin/trade_trigger.sh
echo "--- root crontab ---"; crontab -l
echo "--- host clock ---"; date -u '+UTC   %H:%M %Z'; date '+LOCAL %H:%M %Z'
