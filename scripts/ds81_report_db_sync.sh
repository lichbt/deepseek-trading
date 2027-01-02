#!/bin/bash
# Lightweight sync of research DBs (pipeline.db, trials.db) and research-window
# settings from the coordinator host to ds81 so ds81's 4-hour hourlyreport.service
# reports live auto-research activity and accurate window state without restarting
# the ds81 validation worker.
set -euo pipefail

ROOT="${DS81_REPORT_SYNC_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
DS81_HOST="${DS81_HOST:-ds81}"
REMOTE="${DS81_WORKER_DIR:-/home/btl/deepseek-trading-worker}"
REMOTE_REPO="${DS81_REPO_DIR:-/home/btl/deepseek-trading}"
LOCK_FILE="${DS81_REPORT_SYNC_LOCK:-/tmp/ds81-report-db-sync.lock}"

validate_safe_arg() {
    local name="$1" val="$2"
    case "$val" in
        ""|*[[:space:]\;\'\"\`\$\(\)]*)
            echo "ERROR: unsafe ${name}: ${val}" >&2
            exit 1
            ;;
    esac
}

validate_safe_arg "DS81_HOST" "$DS81_HOST"
validate_safe_arg "DS81_WORKER_DIR" "$REMOTE"
validate_safe_arg "DS81_REPO_DIR" "$REMOTE_REPO"

R="ssh -o ClearAllForwardings=yes -o BatchMode=yes -o ConnectTimeout=10"

exec 9>"$LOCK_FILE"
flock -n 9 || { echo "already running"; exit 0; }

TMP_BASE="${TMPDIR:-/tmp}"
SNAP_DIR="$(mktemp -d "${TMP_BASE%/}/ds81_report_db_sync.XXXXXX")"
trap 'rm -rf "$SNAP_DIR"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for db in pipeline.db trials.db; do
    if [ -f "$ROOT/$db" ]; then
        if command -v sqlite3 >/dev/null 2>&1; then
            sqlite3 "$ROOT/$db" ".timeout 10000" ".backup \"$SNAP_DIR/$db\""
            rsync -az -e "$R" "$SNAP_DIR/$db" "${DS81_HOST}:${REMOTE}/$db"
        else
            rsync -az -e "$R" "$ROOT/$db" "${DS81_HOST}:${REMOTE}/$db"
        fi
    fi
done

# Sync only the non-secret research-window knobs to ds81 .env files
if [ -f "$ROOT/.env" ]; then
    WIN_PAYLOAD=$(python3 - "$ROOT/.env" <<'PY'
import json, sys
keys = ('RESEARCH_WINDOW', 'WEEKEND_FULL_DAY', 'FULL_DAY_DATES')
vals = {}
with open(sys.argv[1]) as fh:
    for line in fh:
        s = line.strip()
        if not s or s.startswith('#') or '=' not in s:
            continue
        k, v = s.split('=', 1)
        k = k.strip()
        if k in keys:
            vals[k] = v.strip()
print(json.dumps(vals))
PY
)
    REMOTE_PY='
import json, os, stat, sys
updates = json.loads(sys.stdin.read())
keys = ("RESEARCH_WINDOW", "WEEKEND_FULL_DAY", "FULL_DAY_DATES")
for path in sys.argv[2:]:
    if not os.path.isfile(path):
        continue
    st = os.stat(path)
    with open(path) as fh:
        lines = fh.readlines()
    out = []
    seen = set()
    for line in lines:
        s = line.strip()
        matched = None
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in keys:
                matched = k
        if matched:
            seen.add(matched)
            if matched in updates:
                out.append(f"{matched}={updates[matched]}\n")
        else:
            out.append(line)
    for k in keys:
        if k in updates and k not in seen:
            out.append(f"{k}={updates[k]}\n")
    new_text = "".join(out)
    if new_text != "".join(lines):
        tmp = f"{path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IMODE(st.st_mode))
        with os.fdopen(fd, "w") as w:
            w.write(new_text)
        os.replace(tmp, path)
'
    REMOTE_PY_B64=$(printf '%s' "$REMOTE_PY" | base64 | tr -d '\n')
    printf '%s' "$WIN_PAYLOAD" | $R "$DS81_HOST" "python3 -c 'import base64,sys; exec(base64.b64decode(sys.argv[1]))' '$REMOTE_PY_B64' '$REMOTE/.env' '$REMOTE_REPO/.env'"
fi

echo "[$(date -Is)] synced report DBs + research window to ${DS81_HOST}"
