#!/usr/bin/env bash
# Zeabur trading interlock — keep the cTrader fix_runner from ever booting there.
#
# Production is the Mac. Exactly one fix_runner may run per broker account, so
# the Zeabur deployment must stay down. Scaling it to 0 is not enough on its
# own: a git push makes Zeabur's control plane re-apply the Deployment manifest
# over the k3s API (:6443), which can reset spec.replicas. A ResourceQuota is a
# separate object the redeploy does not touch, so pods=0 holds regardless.
#
#   ./scripts/zeabur_interlock.sh status   # show quota + deployment + pods
#   ./scripts/zeabur_interlock.sh on       # scale to 0 AND add the pods=0 quota
#   ./scripts/zeabur_interlock.sh off      # remove the quota (leaves replicas 0)
#
# Credentials come from the '#zeabur SSH' block in .env (USERNAME/PASSWORD/IP);
# nothing is stored here. Requires `expect`.
set -euo pipefail

NS=environment-6a602193b0b7a4abeb4e6dca
DEPLOY=service-6a602739536b84a1337cc4bc
QUOTA=zz-no-trading-interlock

cd "$(dirname "$0")/.."
[ -f .env ] || { echo "no .env found" >&2; exit 1; }

RUSER=$(grep -E '^USERNAME=' .env | tail -1 | cut -d= -f2-)
RPW=$(grep -E '^PASSWORD=' .env | tail -1 | cut -d= -f2-)
RIP=$(grep -E '^IP=' .env | tail -1 | cut -d= -f2-)

# Prefer an env-supplied password so the secret need not live in .env at all:
#   ZEABUR_PASSWORD='...' ./scripts/zeabur_interlock.sh on
RPW="${ZEABUR_PASSWORD:-$RPW}"

[ -n "$RUSER" ] && [ -n "$RIP" ] || { echo "zeabur SSH USERNAME/IP missing from .env" >&2; exit 1; }
[ -n "$RPW" ] || { echo "no SSH password: set ZEABUR_PASSWORD in the environment, or PASSWORD= in .env" >&2; exit 1; }
export RUSER RPW RIP

# A shell with no ptys cannot spawn expect ("The system has no more ptys" /
# openpty: Operation not permitted), and every verb then dies with a Tcl
# traceback that reads like a host outage. Detection is a real openpty() attempt,
# not an expect dry run: expect itself starts fine without a pty.
_has_pty() { command -v expect >/dev/null 2>&1 && ./venv/bin/python -c 'import pty; pty.openpty()' 2>/dev/null; }

remote() {
  if ! _has_pty; then
    # Same command strings, no pty: paramiko with the same .env credentials.
    ./venv/bin/python scripts/pod_remote.py "$1"
    return $?
  fi
  RCMD="$1" expect -c '
    set timeout 90
    log_user 0
    spawn ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
        -o LogLevel=ERROR $env(RUSER)@$env(RIP) $env(RCMD)
    # MUST come after spawn: match_max applies to the CURRENT spawn id, so the
    # same line above the spawn silently configures nothing. expect_out(buffer)
    # is capped by match_max (default 2000 BYTES) and the overflow is dropped
    # from the FRONT, so every verb whose output exceeded ~2KB lost its HEAD and
    # still looked like a complete answer: `state` came back as unparseable JSON
    # missing a third of the sleeves, and `logs 100000` returned 44 lines, which
    # reads as log rotation rather than truncation. 2026-09-05.
    match_max 2000000
    expect {
      -re "(?i)password:" { send "$env(RPW)\r"; exp_continue }
      -re "(?i)continue connecting" { send "yes\r"; exp_continue }
      eof
    }
    log_user 1
    puts $expect_out(buffer)'
}

K="sudo -n k3s kubectl"

case "${1:-status}" in
  status)
    remote "echo '=== quota ==='; $K get quota -n $NS;
            echo '=== deploy ==='; $K get deploy $DEPLOY -n $NS;
            echo '=== pods ==='; $K get pods -n $NS;
            echo '=== fix_runner procs ==='; ps aux | grep -c '[f]ix_runner.py'"
    ;;
  on)
    remote "$K scale deploy $DEPLOY -n $NS --replicas=0;
            $K create quota $QUOTA --hard=pods=0 -n $NS 2>&1 | tail -1;
            $K get quota -n $NS"
    ;;
  off)
    # off = interlock RELEASED, which has to mean the book trades again. The quota
    # only GATES pods; it never restored them. A deploy_book.sh run gets replicas=1
    # back as a side effect of the push, but an env-only change (kubectl set env
    # BOOK_SCALE=..., 2026-10-12) pushes nothing — so `off` left spec.replicas at 0
    # and the prop book sat with no runner for ~40 minutes: no entries, no per-pass
    # stop evaluation, no guard sampling, and nothing said so. Scale explicitly and
    # AFTER the quota is gone, or the fresh pod comes up against pods=0. Idempotent:
    # scaling to the replica count it already has is a no-op, not a rollout.
    remote "$K delete quota $QUOTA -n $NS --ignore-not-found;
            $K scale deploy $DEPLOY -n $NS --replicas=1;
            $K get quota -n $NS"
    ;;
  volume)
    # Show what the persistent volume currently holds. The entrypoint seeds
    # /data/pipeline.db only when ABSENT and writes '{}' to fix_runner_state.json
    # only when ABSENT, so a stale volume silently keeps an old book and old
    # pos_ids no matter how many times you redeploy.
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 \
              \( -name 'pipeline.db' -o -name 'fix_runner_state.json' \) \
              -printf '%p  %s bytes  %TY-%Tm-%Td %TH:%TM\n' 2>/dev/null || true"
    ;;
  state)
    # Read-only: dump what the runner believes it owns. This is the ONLY record of a
    # past pass once the pod that ran it has been replaced and its logs are gone —
    # a sleeve with a signal but pos_id null means an open was attempted and failed,
    # while an absent sleeve means it was never evaluated.
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'fix_runner_state.json' \
              -exec cat {} \; 2>/dev/null || true"
    ;;
  halt-status)
    # Read-only: is a halt binding, and which kind. 'daily' lifts at the broker day
    # roll; 'total' NEVER lifts on its own and must be deleted by a human.
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            sudo cat \"\$D/trading_halt.json\" 2>/dev/null || echo 'no halt file — trading normally'"
    ;;
  halt-set)
    # PAUSE new entries WITHOUT flattening. This is the only such primitive: the pod
    # has no HALT_FLATTEN lever (that env var is prop_guard's; fix_runner's guard_tick
    # calls flatten_all unconditionally on a FRESH breach), so a hand-written file is
    # the one way to block entries without closing the book.
    #
    # SAFE BY CONSTRUCTION, two ways:
    #   * kind is hard-coded 'daily', so it ALWAYS self-expires at the broker day roll
    #     (halt_is_active: a daily halt binds only while halt.day == today). This
    #     command cannot create a permanent halt.
    #   * guard_tick never flattens off this file. It calls halt_decision FIRST and
    #     returns when there is no real breach, so it never even reads the halt. Only
    #     run_once reads it, and that path just sets trade=False — reconcile and the
    #     software stops still run.
    #
    # COST: the covered pass takes NO new entries, so a signal flip that day is delayed
    # a pass (or missed outright if it flips back within one bar).
    #
    # The day label must match prop_guard._trading_day at the moment of the PASS, which
    # is the broker clock (America/New_York + 7h), not UTC — computed here rather than
    # remotely because the host has neither the repo nor tzdata guarantees.
    DAY="${2:-$(python3 -c 'import sys; sys.path.insert(0,"."); import prop_guard
from datetime import datetime, timezone
print(prop_guard._trading_day(datetime.now(timezone.utc)))' 2>/dev/null)}"
    [ -n "$DAY" ] || { echo "could not compute the broker day; pass it explicitly: halt-set YYYY-MM-DD" >&2; exit 1; }
    B64=$(printf '{"kind":"daily","day":"%s","dd":0.0,"equity":0.0,"at":"%s","note":"MANUAL pause via zeabur_interlock.sh halt-set — not a real breach"}' \
            "$DAY" "$(date -u +%Y-%m-%dT%H:%M:%S)" | base64 | tr -d '\n')
    echo "writing a DAILY halt for broker day $DAY (self-expires at the roll)"
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            echo '$B64' | base64 -d | sudo tee \"\$D/trading_halt.json\" >/dev/null;
            sudo cat \"\$D/trading_halt.json\""
    ;;
  halt-clear)
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            sudo rm -f \"\$D/trading_halt.json\" && echo 'halt cleared';
            sudo ls -l \"\$D/trading_halt.json\" 2>/dev/null || echo '(no halt file — correct)'"
    ;;
  guard-state)
    # Read-only: the drawdown anchors the breaker fires against.
    #
    # Exists because the guard prints ONLY on error or halt, so a healthy tick and a
    # tick that never ran look identical in the log. This file is the positive
    # evidence: its presence proves prop_guard resolved its state dir onto the
    # VOLUME (it used to write to /app, which is ephemeral and .dockerignore'd, so
    # start_nav re-seeded from current equity on every restart and the static total
    # limit silently re-based downward), and start_nav proves PROP_START_BALANCE
    # took effect rather than being ignored as implausible.
    #
    # An ABSENT file after the pod has been up longer than PROP_GUARD_EVERY x
    # TRIGGER_POLL means the guard is not sampling — treat that as unarmed.
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'prop_guard_state*.json' \
              -printf '%p  %TY-%Tm-%Td %TH:%TM\n' -exec cat {} \; 2>/dev/null \
              || echo 'no guard state on the volume'"
    ;;
  token-export)
    # Print the POD's live token blob, MINIFIED to one line, for pasting into the
    # Zeabur dashboard's CTRADER_TOKENS variable. This is the durable half of the
    # seed-sync: a Dashboard save survives every future Zeabur redeploy, whereas a
    # live-spec patch does not.
    #
    # THIS PRINTS A SECRET. Never leave it in a transcript or shell history:
    #   ./scripts/zeabur_interlock.sh token-export | pbcopy
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            sudo test -f \"\$D/.ctrader_tokens.json\" || { echo 'NO TOKEN FILE on the volume' >&2; exit 1; };
            sudo cat \"\$D/.ctrader_tokens.json\" | tr -d '\n' | tr -d '\r'; echo"
    ;;
  tokens)
    # Read-only: WHICH cTrader pair the pod would actually load, without ever
    # printing a token.
    #
    # WHY THIS EXISTS. _load_tokens takes the NEWER of the CTRADER_TOKENS env seed
    # and the volume's .ctrader_tokens.json (2026-09-08). Before that the env
    # always won, so the file _save_tokens wrote was never read back and the pod
    # came up on a seed whose refresh token its own refresh had already spent —
    # CH_ACCESS_TOKEN_INVALID / NOT TRADING. Which pair wins is now a property of
    # the volume, and the volume is invisible from here without this verb.
    #
    # NEVER PRINTS A TOKEN. Values are hashed ON THE REMOTE and only the first 12
    # hex of sha256 crosses the wire — enough to tell "the file and the seed are
    # the same pair" from "they diverged", which is the whole question. The env
    # blob is read with kubectl on the host for the same reason `risk` greps
    # remotely: the secret must not travel.
    B64=$(cat <<REMOTE | base64 | tr -d '\n'
set -u
fp() { if [ -z "\$1" ]; then echo "ABSENT"; else echo "len \${#1}  sha256:\$(printf %s "\$1" | sha256sum | cut -c1-12)"; fi; }
field() { echo "\$1" | grep -o "\"\$2\"[[:space:]]*:[[:space:]]*\"[^\"]*\"" | sed 's/.*"\(.*\)"\$/\1/' | head -1; }
num()   { echo "\$1" | grep -o "\"\$2\"[[:space:]]*:[[:space:]]*[0-9][0-9.]*" | grep -o '[0-9][0-9.]*' | head -1; }
when()  { [ -n "\$1" ] && date -u -d @\${1%%.*} '+%Y-%m-%d %H:%M UTC' 2>/dev/null || echo "(no timestamp)"; }

D=\$(find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1)
F="\$D/.ctrader_tokens.json"
FILE=""
echo "=== volume file ==="
if [ -n "\$D" ] && [ -f "\$F" ]; then
  stat -c '%n  %s bytes  mtime %y' "\$F"
  FILE=\$(cat "\$F")
  FC=\$(num "\$FILE" created_at)
  echo "  created_at \$FC \$(when "\$FC")   expires \$(when "\$(num "\$FILE" expires_at)")"
  echo "  refresh_token \$(fp "\$(field "\$FILE" refresh_token)")"
  echo "  access_token  \$(fp "\$(field "\$FILE" access_token)")"
else
  FC=""
  echo "  NONE — no rotated pair on the volume. The pod is running on the seed"
  echo "  alone, so the first refresh spends it and the next restart comes up dead."
fi

echo "=== CTRADER_TOKENS seed (from the deployment) ==="
SEED=\$(sudo -n k3s kubectl get deploy $DEPLOY -n $NS -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{"\n"}{end}' 2>/dev/null | grep '^CTRADER_TOKENS=' | cut -d= -f2-)
if [ -z "\$SEED" ]; then
  echo "  NOT SET — the volume file is the only credential."
  SC=""
else
  SC=\$(num "\$SEED" created_at)
  echo "  created_at \$SC \$(when "\$SC")   expires \$(when "\$(num "\$SEED" expires_at)")"
  echo "  refresh_token \$(fp "\$(field "\$SEED" refresh_token)")"
fi

echo "=== which one _load_tokens picks ==="
if [ -z "\$FILE" ]; then echo "  the SEED (no file)";
elif [ -z "\$SEED" ]; then echo "  the FILE (no seed)";
elif [ -z "\$FC" ] || [ -z "\$SC" ]; then echo "  undated on one side — the FILE wins on mtime";
elif [ "\${FC%%.*}" -gt "\${SC%%.*}" ]; then echo "  the FILE (rotated after the seed was pasted)";
else echo "  the SEED (pasted after the file was written)"; fi
echo "  matching refresh_token fingerprints above mean they are the SAME pair."
REMOTE
)
    remote "echo '$B64' | base64 -d | sudo bash"
    ;;
  env)
    # NAMES ONLY — never values. The pod env holds CTRADER_TOKENS, FIX_PASSWORD and
    # broker creds; dumping it would spill them into logs and transcripts. This
    # answers "is FRED_API_KEY / FIX_RISK set?" without disclosing any secret.
    remote "$K get deploy $DEPLOY -n $NS \
              -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}{\"\n\"}{end}' | sort"
    ;;
  risk)
    # VALUES, for the sizing knobs ONLY — an explicit safelist, grepped ON THE
    # REMOTE so nothing else ever crosses the wire. `env` prints names only
    # because the pod env holds CTRADER_TOKENS and FIX_PASSWORD; but "is the book
    # sized the way I think it is?" is unanswerable without these, and a wrong
    # BASE_RISK is a silent 1.5x on every position. None of these are secrets.
    #
    # The CARRY-POLICY knobs are here for the same reason as the guard's, and the
    # scope vars matter as much as the on/off: WEEKEND_FLAT=1 with the wrong
    # instrument set surrenders exposure on sleeves that should hold it, and
    # ROLL_FLAT_INSTRUMENTS decides which sleeves pay a round trip every night.
    # Both are unanswerable from `env`, which only proves the NAME exists.
    #
    # The GUARD knobs are here for the same reason. "Is the drawdown breaker
    # armed?" was previously unanswerable without a pass in the log — `env` shows
    # that PROP_GUARD_HALT EXISTS, and it exists whether its value is 1, 0 or
    # empty, so the name proves nothing. An unarmed breaker looks exactly like an
    # armed one from outside. None of these are secrets either.
    #
    # NEVER widen this to a wildcard.
    remote "$K get deploy $DEPLOY -n $NS \
              -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{\"\n\"}{end}' \
            | grep -E '^(BASE_RISK|BOOK_SCALE|FIX_RISK|RISK_PER_TRADE|FIX_MAXRISK|MAX_RISK_PER_TRADE|WEIGHTING|CLUSTER_CAP|VENUE|RUNNER_MODE|CTRADER_ENV|CTRADER_ACCOUNT_ID|PROP_GUARD_HALT|PROP_GUARD_EVERY|PROP_DAILY_DD_LIMIT|PROP_TOTAL_DD_LIMIT|PROP_HALT_FRACTION|PROP_START_BALANCE|PROP_BROKER_CLOCK_TZ|PROP_GUARD_VENUE|ROLL_FLAT|ROLL_FLAT_INSTRUMENTS|ROLL_FLAT_LEAD_MIN|ROLL_FLAT_GRACE_MIN|WEEKEND_FLAT|WEEKEND_FLAT_INSTRUMENTS)=' \
            | sort"
    ;;
  cache)
    # Read-only: what the runner's OANDA candle cache actually holds. This is the
    # DIRECT evidence for the one-session lag. get_candles_date_range keys the cache
    # on (instrument, granularity, start, end) date strings that are constant for a
    # whole UTC day, and OANDA_CACHE_TTL_HOURS defaults to 24 — so a frame captured
    # at 00:05, before the newest daily bar closed, is still served at the 21:05
    # trade pass. An age in HOURS next to a last-bar date a day behind is the bug.
    remote "$K exec -n $NS deploy/$DEPLOY -- python -c 'import glob,os,time;import pandas as pd;
fs=sorted(glob.glob(\"/app/.cache/oanda/*.parquet\"),key=os.path.getmtime)[-8:];
print(\"%-14s %9s  %s\"%(\"cache file\",\"age\",\"last bar in frame\"));
[print(\"%-14s %6.1f h  %s\"%(os.path.basename(f)[:12],(time.time()-os.path.getmtime(f))/3600,pd.read_parquet(f)[\"date\"].max())) for f in fs]'"
    ;;
  reset-db)
    # THE ONE TO USE WHEN DEPLOYING/RETIRING A SLEEVE. Deletes ONLY pipeline.db so the
    # next pod seeds the newly shipped book, and LEAVES fix_runner_state.json alone.
    # Wiping state while positions are open makes the pod forget it owns them, so it
    # re-enters every sleeve and duplicates the book — the 2026-07-27 failure.
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'pipeline.db' \
              -print -delete 2>/dev/null || true;
            echo '--- state left in place (correct) ---';
            sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'fix_runner_state.json' \
              -printf '%p  %s bytes\n' 2>/dev/null || true"
    ;;
  reset-signal)
    # Clear ONE sleeve's recorded signal so the next pass re-evaluates it from flat.
    #
    # WHY THIS EXISTS: a failed or min-lot-skipped ENTRY used to write FLAT(sig),
    # advancing the recorded signal without opening anything — so the next pass
    # compared sig to itself, found no change, and the sleeve sat flat for weeks.
    # fix_runner no longer does that, but it CANNOT un-advance a signal already
    # written, so an already-stuck sleeve still needs this one-off repair.
    #
    # THIS IS A TRADING ACTION: the next pass will see 0 -> sig and OPEN a position.
    #
    # REQUIRES 0 PODS, and the check below is not a formality. fix_runner loads the
    # state file ONCE at startup (fix_runner.py:656) and writes its in-memory copy
    # back after every pass (:563). Editing the file under a resident pod is
    # therefore useless AND misleading: the edit is clobbered at the next pass, and
    # that pass acts on the stale in-memory signal, so nothing happens and the file
    # afterwards looks untouched.
    #
    # It only ever clears the SIGNAL. pos_id/units/side are left exactly as they
    # are, so this can never invent a position — repairing a real position must
    # still come from broker PosIDs, never from a count or a log line.
    SID="$2"
    [ -n "$SID" ] || { echo "usage: $0 reset-signal <sleeve_id>" >&2; exit 2; }
    PODS=$(remote "$K get pods -n $NS --no-headers 2>/dev/null | grep -c $DEPLOY || true" | tr -dc '0-9')
    if [ "${PODS:-1}" != "0" ]; then
      echo "REFUSING: $PODS pod(s) still running — the resident runner would clobber this edit." >&2
      echo "Run '$0 on' and confirm 0 pods first." >&2
      exit 1
    fi
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'fix_runner_state.json' \
              -exec sudo python3 -c \"
import json,sys
p=sys.argv[1]; sid=sys.argv[2]
d=json.load(open(p))
if sid not in d:
    print('ABSENT: '+sid+' is not in the state file'); sys.exit(1)
before=dict(d[sid])
if before.get('pos_id'):
    print('REFUSING: '+sid+' holds pos_id '+str(before['pos_id'])+' — not a stuck-flat sleeve')
    sys.exit(1)
d[sid]['signal']=0
json.dump(d, open(p,'w'), indent=2)
print('before: '+json.dumps(before))
print('after : '+json.dumps(d[sid]))
\" {} \"$SID\" \; 2>/dev/null"
    ;;
  set-stop)
    # Re-anchor ONE sleeve's stop to a price you supply.
    #
    # WHY THIS EXISTS: `FLAT()` carries no carry_* keys, so until 2026-08-26 any
    # reopen that was REJECTED (the Saturday pass into a shut index, say) threw the
    # roll-flat carry away, and the next pass that filled silently re-anchored the
    # stop to that day's price. keep_carry() closes the hole going forward but
    # cannot rebuild a carry already lost — the wrong number is simply what the
    # state file now holds. Live case: nas100usd_..._164540_i1 held +1 continuously
    # from the 2026-07-29 bar, so the model's stop belongs at ~27092, but the prop
    # book carried 28954.46 (Monday 2026-08-17's price - 2xATR), 1862 points tight.
    #
    # IT DOES NOT TOUCH THE BROKER. Only `stop` (and `carry_stop` when the sleeve is
    # flat between a roll-flat close and its reopen) are rewritten. That is enough:
    # roll_flat_close's flatten_all copies `st['stop']` into `carry_stop`
    # (fix_runner.py:_carry), and the reopen attaches the carry AT ORDER TIME. So an
    # edit made while a position is still open reaches the broker at the next roll,
    # with no live amend and no unprotected instant.
    #
    # THIS CHANGES REAL RISK. A repaired stop is usually WIDER than the one it
    # replaces — that is the whole point, the model's stop is further away — so the
    # position's downside grows. Read the before/after distance before approving.
    #
    # REQUIRES 0 PODS, for the same reason reset-signal does: fix_runner loads the
    # state file ONCE at startup and writes its in-memory copy back after every
    # pass, so an edit under a resident pod is clobbered AND invisible.
    SID="${2:-}"; NEWSTOP="${3:-}"
    [ -n "$SID" ] && [ -n "$NEWSTOP" ] || { echo "usage: $0 set-stop <sleeve_id> <price>" >&2; exit 2; }
    PODS=$(remote "$K get pods -n $NS --no-headers 2>/dev/null | grep -c $DEPLOY || true" | tr -dc '0-9')
    if [ "${PODS:-1}" != "0" ]; then
      echo "REFUSING: $PODS pod(s) still running — the resident runner would clobber this edit." >&2
      echo "Run '$0 on' and confirm 0 pods first." >&2
      exit 1
    fi
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'fix_runner_state.json' \
              -exec sudo python3 -c \"
import json,sys
p=sys.argv[1]; sid=sys.argv[2]; new=float(sys.argv[3])
d=json.load(open(p))
if sid not in d:
    print('ABSENT: '+sid+' is not in the state file'); sys.exit(1)
before=dict(d[sid])
side=before.get('side') or before.get('carry_side') or 0
if new <= 0:
    print('REFUSING: stop must be positive'); sys.exit(1)
if not side:
    print('REFUSING: '+sid+' records no side — nothing to anchor a stop to'); sys.exit(1)
touched=[]
if before.get('stop') is not None:
    d[sid]['stop']=new; touched.append('stop')
if before.get('carry_stop') is not None:
    d[sid]['carry_stop']=new; touched.append('carry_stop')
if not touched:
    print('REFUSING: '+sid+' holds neither stop nor carry_stop — nothing to repair')
    sys.exit(1)
json.dump(d, open(p,'w'), indent=2)
old=before.get('stop') if before.get('stop') is not None else before.get('carry_stop')
print('sleeve : '+sid+'  side '+str(side)+'  pos_id '+str(before.get('pos_id')))
print('fields : '+', '.join(touched))
print('stop   : '+str(old)+'  ->  '+str(new)+'   ('+('WIDER' if (side>0 and new<old) or (side<0 and new>old) else 'TIGHTER')+' by '+str(round(abs(new-old),4))+')')
print('before : '+json.dumps(before))
print('after  : '+json.dumps(d[sid]))
\" {} \"$SID\" \"$NEWSTOP\" \; 2>/dev/null"
    ;;
  trigger)
    # Ask the runner to do ONE full trading pass. This is a TRADING ACTION.
    #
    # Under RUNNER_MODE=cron the pod never starts a pass by itself, so this file is the
    # only thing that makes it trade. Writing a file rather than `kubectl exec`-ing a
    # second fix_runner is deliberate: state is loaded once at startup and written back,
    # so two processes would clobber each other's pos_ids. The resident stays the only
    # writer, and the file waits on disk if the pod happens to be restarting.
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            [ -n \"\$D\" ] || { echo 'no data PVC found' >&2; exit 1; };
            sudo touch \"\$D/trade_now\";
            sudo ls -l \"\$D/trade_now\""
    ;;
  trigger-status)
    # Read-only. Answers the two questions that matter the morning after:
    #   * trade_now still PRESENT  -> nobody consumed it; the runner is dead or wedged.
    #   * last_pass.json age       -> when a pass last completed, and whether it succeeded.
    # The receipt exists because pod logs retain only ~3h, so by morning the log is gone
    # and "never ran" is otherwise indistinguishable from "ran and failed".
    remote "D=\$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' | head -1);
            echo '--- pending trigger (present = NOT consumed) ---';
            sudo ls -l \"\$D/trade_now\" 2>/dev/null || echo 'none pending (correct between passes)';
            echo '--- last completed pass ---';
            sudo cat \"\$D/last_pass.json\" 2>/dev/null || echo 'no receipt yet'"
    ;;
  cron-tz-check)
    # Does THIS cron honour CRON_TZ? If not, the UTC pin silently does nothing and the
    # trigger fires 8h early on a +08 host. Debian/Ubuntu vixie-cron documents it; verify
    # rather than trust, because being wrong here means trading an unclosed bar.
    remote "echo -n 'CRON_TZ in the cron binary: ';
            sudo strings /usr/sbin/cron 2>/dev/null | grep -ic 'cron_tz' || echo 0;
            echo '--- cron package ---'; dpkg -l cron 2>/dev/null | tail -1"
    ;;
  cron-show)
    # Read-only: host clock, and whether the trigger cron is installed. The clock matters
    # because the trade time is 00:15 UTC and this host does NOT run on UTC — the guard
    # inside trade_trigger.sh therefore tests the UTC hour rather than trusting local time.
    remote "date -u '+host UTC   : %Y-%m-%d %H:%M'; date '+host LOCAL : %Y-%m-%d %H:%M %Z';
            echo '--- root crontab ---';
            sudo crontab -l 2>/dev/null || echo '(none installed)'"
    ;;
  cron-install)
    # Install the daily trigger. Until this exists, a RUNNER_MODE=cron pod trades NEVER.
    #
    # TIMEZONE: this cron is 3.0pl1-184ubuntu2 with NO CRON_TZ support (verified with
    # `cron-tz-check`), and the host runs +08 — so a UTC trade time cannot be written as
    # a schedule. Hardcoding a local hour would work today and break silently if the host
    # TZ ever moved. Instead cron fires HOURLY at :15 and the guard inside the script
    # acts only in the 00:00 UTC hour: correct regardless of host timezone or DST.
    #
    # WHY 00:15 UTC AND NOT 21:05: the broker publishes its trading schedule in
    # Europe/Bucharest, NOT UTC. In summer (UTC+3) indices/metals/oil run 01:05-23:50
    # Bucharest = 22:05-20:50 UTC, and FX runs 00:05-23:55 = 21:05-20:55 UTC. So the old
    # 21:05 UTC pass sat 15 minutes INSIDE the index close — every index order was
    # rejected before the broker even persisted it (observed 2026-07-28: nas100usd i9
    # "ENTRY FAILED", zero orders in the broker's 21:00-22:00 history) — and every FX
    # order raced the session reopening at exactly 21:05. Winter (UTC+2) shifts the index
    # window to 23:05-21:50 UTC, so the only slot open in BOTH regimes is roughly
    # 23:15-20:50 UTC. 00:15 UTC sits inside that for every instrument year-round, at the
    # cost of acting ~3h after the 21:00 UTC daily bar close instead of ~5 minutes.
    #
    # The command is a SCRIPT, not an inline crontab line, so no '%' needs escaping
    # through bash -> expect -> ssh -> crontab. Shipped base64 for the same reason.
    TRIG_SH='#!/bin/sh
# Fire the daily trading trigger in the 00:00 UTC hour. Installed by
# scripts/zeabur_interlock.sh cron-install — edit there, not here.
[ "$(date -u +%H)" = "00" ] || exit 0
D=$(find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name "pvc-*data-service*" | head -1)
[ -n "$D" ] || { echo "trade_trigger: no data PVC found" >&2; exit 1; }
touch "$D/trade_now"
'
    B64=$(printf '%s' "$TRIG_SH" | base64 | tr -d '\n')
    remote "echo '$B64' | base64 -d | sudo tee /usr/local/bin/trade_trigger.sh >/dev/null;
            sudo chmod 755 /usr/local/bin/trade_trigger.sh;
            (sudo crontab -l 2>/dev/null | grep -v 'trade_trigger\|trade_now' || true;
             echo '15 * * * * /usr/local/bin/trade_trigger.sh') | sudo crontab -;
            echo '--- script ---'; sudo cat /usr/local/bin/trade_trigger.sh;
            echo '--- crontab ---'; sudo crontab -l"
    ;;
  reset-volume)
    # ONLY safe when the account is FLAT. Wipes state too — see reset-db above.
    # Delete both so the next pod seeds the shipped book and owns NOTHING.
    remote "sudo find /var/lib/rancher/k3s/storage -maxdepth 3 \
              \( -name 'pipeline.db' -o -name 'fix_runner_state.json' \) \
              -print -delete 2>/dev/null || true;
            echo '--- remaining ---';
            sudo find /var/lib/rancher/k3s/storage -maxdepth 3 \
              \( -name 'pipeline.db' -o -name 'fix_runner_state.json' \) 2>/dev/null || true"
    ;;
  image)
    # Which image would a pod actually run? A push triggers a Zeabur build; until it
    # finishes the Deployment still points at the PREVIOUS image, whose fix_runner
    # predates the VENUE flag and would boot into the FIX path with the old book.
    #
    # The tag comes back over the remote shell with a trailing CR. Any script that
    # polls for "did the build land yet" MUST `tr -d '\r'` before comparing, or the
    # tag never equals the one you captured and every poll reads as a fresh build.
    # That false positive cost an hour on 2026-08-06 while the build had in fact
    # not started at all. A build that has genuinely landed also resets
    # spec.replicas to 1 — check `status` for that, not just the tag.
    remote "$K get deploy $DEPLOY -n $NS -o jsonpath='{.spec.template.spec.containers[0].image}{\"\n\"}';
            echo '--- replicasets (newest first) ---';
            $K get rs -n $NS --sort-by=.metadata.creationTimestamp \
              -o custom-columns=NAME:.metadata.name,DESIRED:.spec.replicas,CREATED:.metadata.creationTimestamp | tail -4"
    ;;
  logs)
    # $2 must expand LOCALLY: escaped, it reaches the remote shell as a literal
    # ${2:-60} with no positional args set, so every call silently tailed 60.
    remote "$K logs -n $NS deploy/$DEPLOY --tail=${2:-60}"
    ;;
  nudge)
    # After the quota is removed the ReplicaSet may sit in exponential backoff from
    # the pod-creation denials and take minutes to retry. A rollout restart forces a
    # fresh ReplicaSet and an immediate pod. This STARTS TRADING.
    remote "$K rollout restart deploy $DEPLOY -n $NS;
            sleep 10; $K get deploy $DEPLOY -n $NS; $K get pods -n $NS"
    ;;
  up)
    # Release the interlock AND scale to 1. Use this after 'on' when NO push followed:
    # 'on' scales replicas to 0, and 'off' only deletes the quota — so without a push
    # (which resets spec.replicas to 1) 'off' alone leaves the deployment at 0/0.
    #
    # This no longer starts trading. Under RUNNER_MODE=cron the pod boots and WAITS on
    # /data/trade_now; the old "runner does a full pass on boot" behaviour is gone.
    # A green pod is therefore NOT evidence that anything traded.
    #
    # Still never run it while a fix_runner is alive on the Mac: exactly one runner
    # per broker account, always.
    remote "$K delete quota $QUOTA -n $NS 2>&1 | tail -1;
            $K scale deploy $DEPLOY -n $NS --replicas=1;
            sleep 5; $K get deploy $DEPLOY -n $NS; $K get pods -n $NS"
    ;;
  health-probe)
    # READ-ONLY, single round trip: the raw material for scripts/prop_health.py.
    #
    # WHY ONE VERB. prop_health wants pod state, runner liveness, the pass receipt
    # and the guard's own state file. Asking for each with its own verb means five
    # expect+ssh spawns per run, and five chances for one flaky round trip to read
    # as UNKNOWN. This emits all of it once.
    #
    # LINE PROTOCOL: KEY=value, one per line. JSON payloads (last_pass.json, the
    # guard state file) are base64 so their newlines and quotes cannot split or
    # corrupt a line. Nothing here mutates: no scale, no exec, no writes.
    B64=$(cat <<'REMOTE' | base64 | tr -d '\n'
set -u
NS="$1"; DEPLOY="$2"
K="sudo -n k3s kubectl"

echo "HEALTH_NOW=$(date -u +%s)"

DEP=$($K get deploy "$DEPLOY" -n "$NS" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)
RDY=$($K get deploy "$DEPLOY" -n "$NS" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)
AVL=$($K get deploy "$DEPLOY" -n "$NS" -o jsonpath='{.status.availableReplicas}' 2>/dev/null || true)
# WHY THE ERROR IS EXPORTED: an ABSENT Deployment and an UNREACHABLE kubelet both
# leave DEPLOY_DESIRED empty, and the checker read both as "unknown" — so a service
# Zeabur suspended and deleted (2026-11-07: crash loop on cTrader auth, suspended
# CRASHED, book dead 22h) reported as a question mark instead of a red FAIL, on
# every 4-hourly run. The error text separates the two: NotFound means the object
# is GONE (the book is not running), anything else means we could not ask.
if [ -z "$DEP" ]; then
  echo "DEPLOY_ERR=$($K get deploy "$DEPLOY" -n "$NS" 2>&1 | head -1 | tr -d '\r')"
else
  echo "DEPLOY_ERR=NONE"
fi
echo "DEPLOY_DESIRED=${DEP:-UNKNOWN}"
echo "DEPLOY_READY=${RDY:-0}"
echo "DEPLOY_AVAILABLE=${AVL:-0}"

# One line per pod, newest first is not guaranteed, so the caller reads them all.
PODJ=$($K get pods -n "$NS" -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.status.phase}{"|"}{.status.containerStatuses[0].restartCount}{"|"}{.status.startTime}{"\n"}{end}' 2>/dev/null | grep "$DEPLOY" || true)
echo "POD_JSON=$(printf '%s' "$PODJ" | tr '\n' ';')"

# Counts HOST-visible processes; a container process is visible from the k3s host.
echo "FIX_RUNNER_PROCS=$(ps aux | grep -c '[f]ix_runner.py' || true)"

ENV=$($K get deploy "$DEPLOY" -n "$NS" -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}={.value}{"\n"}{end}' 2>/dev/null || true)
for k in VENUE RUNNER_MODE TRIGGER_POLL PROP_GUARD_HALT PROP_GUARD_EVERY PROP_GUARD_VENUE \
         PROP_DAILY_DD_LIMIT PROP_TOTAL_DD_LIMIT PROP_HALT_FRACTION PROP_START_BALANCE BASE_RISK \
         BOOK_SCALE; do
  v=$(printf '%s\n' "$ENV" | grep "^${k}=" | head -1 | cut -d= -f2-)
  echo "ENV_${k}=${v:-UNSET}"
done

D=$(sudo find /var/lib/rancher/k3s/storage -maxdepth 2 -type d -name 'pvc-*data-service*' 2>/dev/null | head -1)
echo "DATA_DIR=${D:-NONE}"
if [ -n "$D" ] && [ -f "$D/trade_now" ]; then
  echo "TRADE_NOW_PRESENT=1"
  echo "TRADE_NOW_MTIME=$(stat -c %Y "$D/trade_now" 2>/dev/null || echo 0)"
else
  echo "TRADE_NOW_PRESENT=0"; echo "TRADE_NOW_MTIME=0"
fi
if [ -n "$D" ] && [ -f "$D/last_pass.json" ]; then
  echo "LAST_PASS_MTIME=$(stat -c %Y "$D/last_pass.json" 2>/dev/null || echo 0)"
  echo "LAST_PASS_B64=$(sudo base64 "$D/last_pass.json" 2>/dev/null | tr -d '\n')"
else
  echo "LAST_PASS_MTIME=0"; echo "LAST_PASS_B64=NONE"
fi

# The guard names its state file by venue (prop_guard_state_<venue>.json), so a pod
# may hold more than one across a venue change. Emit each; the caller picks.
GS=$(sudo find /var/lib/rancher/k3s/storage -maxdepth 3 -name 'prop_guard_state*.json' 2>/dev/null | sort)
echo "GUARD_STATE_NAMES=$(printf '%s' "$GS" | tr '\n' ',')"
for g in $GS; do
  echo "GUARD_FILE=$(basename "$g")"
  echo "GUARD_B64=$(sudo base64 "$g" 2>/dev/null | tr -d '\n')"
done

# OANDA is the pod's DATA source (signals AND the live prices behind the software
# stop check); only execution is cTrader. It is probed from INSIDE the container so
# it exercises the pod's own egress and its own OANDA_API_TOKEN, not this Mac's —
# a probe run here would pass while the pod is locked out. Read-only: one candles
# request, no order, no state. The base URL is imported from data_fetcher so this
# cannot drift from the URL the runner actually uses. Never prints the token.
OANDA=$($K exec -n "$NS" deploy/"$DEPLOY" -- python -c '
import os
import time
import requests
import data_fetcher as df
tok = os.getenv("OANDA_API_TOKEN", "")
if not tok:
    print("OANDA_STATUS=NOT_CONFIGURED")
else:
    try:
        # Two attempts, not one: on 2026-09-17 the single-shot probe got a 504
        # HTML page from OANDA/Cloudflare while the API was healthy from the Mac
        # and the runner (which retries 3x) was unaffected. A transient edge
        # error must not page "go and look" as if the price feed were dead.
        r = None
        for attempt in (1, 2):
            r = requests.get(df.OANDA_BASE_URL + "/v3/instruments/EUR_USD/candles",
                             params={"granularity": "H1", "count": 2},
                             headers={"Authorization": "Bearer " + tok}, timeout=15)
            if r.status_code == 200 or attempt == 2:
                break
            time.sleep(3)
        if r.status_code != 200:
            print("OANDA_STATUS=FAIL")
            print("OANDA_ERROR=HTTP %d %s" % (r.status_code, r.text[:120].replace("\n", " ")))
        else:
            c = r.json().get("candles", [])
            print("OANDA_STATUS=" + ("OK" if c else "EMPTY"))
            if c:
                print("OANDA_LAST=" + str(c[-1].get("time", "")))
    except Exception as e:
        print("OANDA_STATUS=FAIL")
        print("OANDA_ERROR=" + str(e)[:160])
' 2>/dev/null || echo "OANDA_STATUS=UNREACHABLE")
echo "$OANDA"
REMOTE
)
    remote "echo '$B64' | base64 -d | sudo bash -s -- $NS $DEPLOY"
    ;;
  *)
    echo "usage: $0 {status|on|off|volume|state|env|cache|trigger|trigger-status|cron-show|cron-install|cron-tz-check|reset-db|reset-signal|set-stop|reset-volume|image|logs|nudge|up|risk|health-probe}" >&2; exit 2 ;;
esac
