#!/bin/sh
set -eu

mkdir -p /data

if [ ! -f /data/pipeline.db ]; then
  cp /app/pipeline.db /data/pipeline.db
fi

if [ ! -f /data/fix_runner_state.json ]; then
  # A fresh volume must own NOTHING. This used to seed from the image's committed
  # copy, so a new deploy booted believing it held six cTrader PosIDs — four of
  # which no longer existed at the broker. On this venue a close aimed at a dead
  # PosID is not rejected, it OPENS the opposite position (no REDUCE_ONLY over
  # FIX), so inherited state does not fail safe. Start empty and let the first
  # reconcile learn what is actually open.
  echo '{}' > /data/fix_runner_state.json
fi

ln -sf /data/pipeline.db /app/pipeline.db
ln -sf /data/fix_runner_state.json /app/fix_runner_state.json

# The FRED release calendar is STATE, not image content: the image ships no .db
# (.dockerignore drops *.db), so without this link it lives in the container's
# writable layer and every recreate starts with no `fred_release_dates` at all.
# Seen on 2026-12-12: the recreate wiped it, the boot refresh answered 502, and
# all 6 news sleeves + the calendar sleeve gated on days_to_event=60 and traded
# flat with nothing in the log to say so. Created empty here; the boot refresh
# (and the 03:40 ds81 cron) fills it.
ln -sf /data/macro_data.db /app/macro_data.db

python -c 'from pipeline_utils import init_db; init_db()'

# FRED release calendar. `news`-archetype sleeves gate on days_to_event; with no
# fred_release_dates table inject_event_columns degrades to days_to_event=60 on
# every bar, so each news sleeve trades flat forever and looks like discipline.
# macro_data.db is NOT baked into the image (.dockerignore drops *.db), so the
# table only exists if someone fetches it — and FRED projects just 78-97 days
# ahead, so a boot-time refresh plus the ds81 daily cron is the cadence.
# Failure must never block boot: the calendar lives on, the news sleeves do not.
python -c 'import fred_events; print("fred releases", fred_events.refresh_release_dates())' \
  || echo 'FRED calendar refresh failed — news sleeves stay flat until it succeeds' >&2

exec python -u fix_runner.py --live
