#!/usr/bin/env bash
# Install the ds81 cron jobs for the prop runner, the same way
# scripts/zeabur_interlock.sh cron-install did for the pod:
#
#   sudo ./scripts/ds81_install_cron.sh
#
# Three jobs plus the FRED calendar refresh:
#   1. daily pass       — 15 * * * * , acts only in the 01:00 UTC hour (all TFs)
#   2. intraday pass    — 2 * * * *  , hourly :02 UTC (H1 every hour; H4 on 4h broker closes)
#   3. prop_health      — 7 */4 * * * , the 4-hourly heartbeat to Telegram
#   4. fred_refresh     — 40 3 * * * , refills fred_release_dates (news sleeves)
#
# ubuntu/debian cron has no CRON_TZ support, so cron fires HOURLY at :15 and the
# script acts only in the 01:00 UTC hour — correct whatever the host timezone is.
#
# 01:15 UTC, not 00:15. The venue's AUS200 (symbol 125) is closed 00:30-01:10 UTC
# every day for its rollover, and the 00:15 pass sat close enough to that break
# that AU200 re-entries were rejected MARKET_CLOSED on 2026-12-03 and again on
# 2026-12-04 (the order landed 00:21:50; the broker had already shut it, the
# published symbol schedule still said open until 00:29:55). 01:15 is inside the
# session and still after the broker's day roll, so every sleeve sees the same
# completed daily bar it saw at 00:15.
set -euo pipefail
D=/srv/ctrader/data
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/srv/ctrader/logs
# Cron runs as whoever invoked this script. A root-owned log dir silently kills
# the job: the redirect fails before the command runs and cron has nowhere to
# say so (2026-12-14: btl's fred_refresh never executed, no fred.log ever
# existed). Fall back to a directory that user can actually write.
mkdir -p "$LOG" 2>/dev/null || true
[ -w "$LOG" ] || LOG="$HOME"

cat > /usr/local/bin/trade_trigger.sh <<'EOF'
#!/bin/sh
# Fire the daily trading trigger in the 01:00 UTC hour. Installed by
# scripts/ds81_install_cron.sh — edit there, not here.
[ "$(date -u +%H)" = "01" ] || exit 0
D=/srv/ctrader/data
[ -d "$D" ] || { echo "trade_trigger: no $D" >&2; exit 1; }
touch "$D/trade_now"
EOF
chmod 755 /usr/local/bin/trade_trigger.sh

cat > /usr/local/bin/trade_intraday_trigger.sh <<'EOF'
#!/bin/sh
# Fire the hourly intraday (H1/H4) trading trigger at :02 past every UTC hour.
# Timezone-independent (minute :02 is identical in every whole-hour timezone);
# fix_runner uses the NY-aligned broker clock to gate H4 on 4h bar closes and
# skips silently with zero broker calls when no intraday sleeves are due.
# Installed by scripts/ds81_install_cron.sh — edit there, not here.
D=/srv/ctrader/data
[ -d "$D" ] || { echo "trade_intraday_trigger: no $D" >&2; exit 1; }
touch "$D/trade_intraday_now"
EOF
chmod 755 /usr/local/bin/trade_intraday_trigger.sh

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

# --- FRED release calendar ---------------------------------------------------
# `news` sleeves gate on days_to_event, so this table must exist in the runner's
# macro_data.db. It is not baked into the image and FRED projects only 78-97 days
# ahead; the entrypoint refreshes on boot, this keeps a long-lived container fed.
# The wrapper has to live where the invoking user can write: /usr/local/bin when
# root runs this, $HOME/bin for the docker-group user (2026-12-14: the wrapper
# was missing entirely, so no daily refresh had ever run and fred.log was never
# created).
FRED_BIN=/usr/local/bin
[ -w "$FRED_BIN" ] || { FRED_BIN="$HOME/bin"; mkdir -p "$FRED_BIN"; }
cat > "$FRED_BIN/fred_refresh.sh" <<'EOF'
#!/bin/sh
docker exec ctrader-runner python -c 'import fred_events; print("fred releases", fred_events.refresh_release_dates())'
EOF
chmod 755 "$FRED_BIN/fred_refresh.sh"

( crontab -l 2>/dev/null | grep -v 'trade_trigger\|trade_intraday_trigger\|trade_now\|trade_intraday_now\|prop_health\|fred_refresh' || true
  echo '15 * * * * /usr/local/bin/trade_trigger.sh'
  echo '2 * * * * /usr/local/bin/trade_intraday_trigger.sh'
  echo "7 */4 * * * /usr/local/bin/prop_health.sh >> $LOG/health.log 2>&1"
  echo "40 3 * * * $FRED_BIN/fred_refresh.sh >> $LOG/fred.log 2>&1"
) | crontab -

echo "--- trigger script ---"; cat /usr/local/bin/trade_trigger.sh
echo "--- intraday trigger script ---"; cat /usr/local/bin/trade_intraday_trigger.sh
echo "--- root crontab ---"; crontab -l
[ -f /srv/ctrader/health.env ] && echo "health.env: present" \
  || echo "health.env: MISSING — prop_health will run but cannot send (dry-run only)"
echo "--- host clock ---"; date -u '+UTC   %H:%M %Z'; date '+LOCAL %H:%M %Z'
