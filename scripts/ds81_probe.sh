#!/usr/bin/env bash
# ds81 trading-host probe — the production book's replacement for
# zeabur_interlock.sh's health-probe/logs, same KEY=value line protocol so
# scripts/prop_health.py and scripts/book_watch.py read it unchanged.
#
#   PROP_PROBE=./scripts/ds81_probe.sh ./venv/bin/python scripts/prop_health.py
#
# Read-only: docker inspect/logs/exec plus cat of the volume files. No pass is
# triggered, no order placed, nothing written on the host.
set -uo pipefail

V=./scripts/ds81_probe.sh
CONTAINER="${DS81_CONTAINER:-ctrader-runner}"
DATA="${DS81_DATA:-/srv/ctrader/data}"
ENVF="${DS81_ENV:-/srv/ctrader/env}"
# Runs on the Mac (ssh) or ON ds81 itself, where the monitoring cron lives and
# there is no ssh config for the host's own name.
if [ "${DS81_LOCAL:-0}" = 1 ] || [ "$(hostname -s)" = ds81 ]; then
  run() { bash -c "$1"; }
else
  run() { ssh -o ClearAllForwardings=yes -o BatchMode=yes -o ConnectTimeout=10 ds81 "$1"; }
fi

case "${1:-health-probe}" in
  health-probe)
    run "
      echo HEALTH_NOW=\$(date -u +%s)
      ST=\$(docker inspect -f '{{.State.Status}}' $CONTAINER 2>/dev/null || echo missing)
      if [ \"\$ST\" = running ]; then
        echo DEPLOY_DESIRED=1
        echo DEPLOY_READY=1
        echo DEPLOY_AVAILABLE=1
        echo DEPLOY_ERR=NONE
        RT=\$(docker inspect -f '{{.RestartCount}}' $CONTAINER 2>/dev/null || echo 0)
        STIME=\$(docker inspect -f '{{.State.StartedAt}}' $CONTAINER 2>/dev/null | cut -d. -f1)
        echo \"POD_JSON=$CONTAINER|Running|\$RT|\$STIME;\"
      elif [ \"\$ST\" = missing ]; then
        echo DEPLOY_DESIRED=0; echo DEPLOY_READY=0; echo DEPLOY_AVAILABLE=0
        echo DEPLOY_ERR=not found: no $CONTAINER container
        echo POD_JSON=
      else
        echo DEPLOY_DESIRED=1; echo DEPLOY_READY=0; echo DEPLOY_AVAILABLE=0
        echo DEPLOY_ERR=NONE
        echo \"POD_JSON=$CONTAINER|Failed|0|;\"
      fi
      # pgrep is absent from the image, and docker top cannot read this host's ps
      # columns, so count from the host's own process table (container procs show).
      N=\$(ps aux | grep -c '[f]ix_runner.py' || true)
      echo FIX_RUNNER_PROCS=\${N:-0}
      for k in VENUE RUNNER_MODE PROP_GUARD_HALT PROP_GUARD_EVERY PROP_GUARD_VENUE \
               PROP_DAILY_DD_LIMIT PROP_TOTAL_DD_LIMIT PROP_HALT_FRACTION \
               PROP_START_BALANCE BASE_RISK BOOK_SCALE; do
        v=\$(grep -E \"^\$k=\" $ENVF 2>/dev/null | tail -1 | cut -d= -f2-)
        echo \"ENV_\$k=\${v:-UNSET}\"
      done
      echo DATA_DIR=$DATA
      if [ -f $DATA/trade_now ]; then
        echo TRADE_NOW_PRESENT=1
        echo TRADE_NOW_MTIME=\$(stat -c %Y $DATA/trade_now 2>/dev/null || echo 0)
      else
        echo TRADE_NOW_PRESENT=0; echo TRADE_NOW_MTIME=0
      fi
      if [ -f $DATA/last_pass.json ]; then
        echo LAST_PASS_MTIME=\$(stat -c %Y $DATA/last_pass.json 2>/dev/null || echo 0)
        echo LAST_PASS_B64=\$(base64 -w0 $DATA/last_pass.json 2>/dev/null)
      else
        echo LAST_PASS_MTIME=0; echo LAST_PASS_B64=NONE
      fi
      if [ -f $DATA/trade_intraday_now ]; then
        echo INTRADAY_NOW_PRESENT=1
        echo INTRADAY_NOW_MTIME=\$(stat -c %Y $DATA/trade_intraday_now 2>/dev/null || echo 0)
      else
        echo INTRADAY_NOW_PRESENT=0; echo INTRADAY_NOW_MTIME=0
      fi
      if [ -f $DATA/last_intraday_pass.json ]; then
        echo LAST_INTRADAY_PASS_MTIME=\$(stat -c %Y $DATA/last_intraday_pass.json 2>/dev/null || echo 0)
        echo LAST_INTRADAY_PASS_B64=\$(base64 -w0 $DATA/last_intraday_pass.json 2>/dev/null)
      else
        echo LAST_INTRADAY_PASS_MTIME=0; echo LAST_INTRADAY_PASS_B64=NONE
      fi
      if [ -f $DATA/pipeline.db ]; then
        echo INTRADAY_TFS=\$(python3 -c \"import sqlite3; c=sqlite3.connect('$DATA/pipeline.db'); print(','.join(sorted({(r[0] or '').strip().upper() for r in c.execute(\\\"select timeframe from strategies where status='paper_trading'\\\") if (r[0] or '').strip().upper() in ('H4','H1')})))\" 2>/dev/null || true)
      else
        echo INTRADAY_TFS=
      fi
      echo 'GUARD_STATE_NAMES='\$(ls $DATA/prop_guard_state*.json 2>/dev/null | xargs -r -n1 basename | tr '\n' ',')
      for g in $DATA/prop_guard_state*.json; do
        [ -f \"\$g\" ] || continue
        echo GUARD_FILE=\$(basename \$g)
        echo GUARD_B64=\$(base64 -w0 \$g 2>/dev/null)
      done
      docker exec $CONTAINER python -c '
import os, time, requests, data_fetcher as df
tok = os.getenv(\"OANDA_API_TOKEN\", \"\")
if not tok:
    print(\"OANDA_STATUS=NOT_CONFIGURED\")
else:
    try:
        r = None
        for attempt in (1, 2):
            r = requests.get(df.OANDA_BASE_URL + \"/v3/instruments/EUR_USD/candles\",
                             params={\"granularity\": \"H1\", \"count\": 2},
                             headers={\"Authorization\": \"Bearer \" + tok}, timeout=15)
            if r.status_code == 200 or attempt == 2:
                break
            time.sleep(3)
        if r.status_code != 200:
            print(\"OANDA_STATUS=FAIL\")
            print(\"OANDA_ERROR=HTTP %d %s\" % (r.status_code, r.text[:120].replace(chr(10), \" \")))
        else:
            c = r.json().get(\"candles\", [])
            print(\"OANDA_STATUS=\" + (\"OK\" if c else \"EMPTY\"))
            if c:
                print(\"OANDA_LAST=\" + str(c[-1].get(\"time\", \"\")))
    except Exception as e:
        print(\"OANDA_STATUS=FAIL\")
        print(\"OANDA_ERROR=\" + str(e)[:160])
' 2>/dev/null || echo OANDA_STATUS=UNREACHABLE
    "
    ;;
  logs)
    # book_watch.auth_reject_line reads the LAST auth event, so newest-first tail.
    run "docker logs --tail ${2:-400} $CONTAINER 2>&1"
    ;;
  risk)
    run "
      grep -E '^(PROP_GUARD_HALT|PROP_GUARD_EVERY|BASE_RISK|BOOK_SCALE)=' $ENVF 2>/dev/null || true
    "
    ;;
  guard-state)
    run "cat $DATA/prop_guard_state_ctrader.json $DATA/prop_guard_state.json 2>/dev/null"
    ;;
  state)
    run "cat $DATA/fix_runner_state.json 2>/dev/null"
    ;;
  *)
    echo "usage: $0 {health-probe|logs [n]|risk|guard-state|state}" >&2
    exit 2
    ;;
esac
