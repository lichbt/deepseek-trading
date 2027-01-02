#!/bin/bash
# 24/7 auto research loop — restarts each batch automatically
# Managed by launchd: ~/Library/LaunchAgents/com.lich.autoresearch.plist

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$PROJECT_DIR/venv/bin/python"
LOG_DIR="$PROJECT_DIR/.auto-research-logs"
MAX_ITER=31   # RESTORED to 31 on 2026-08-27; it was cut to 20 on 2026-07-24
# because "at ~4 min/iter on the gateway a full 31-instrument batch always hit the
# 2 h watchdog cap and got killed 1-2 iters short". That premise is now 17x stale:
# a measured batch on 2026-08-27 ran 14 iterations in 193s = 13.8 s/iter, so 31
# projects to ~7 minutes against the 2 h ABS_LIMIT. The gateway it described was
# replaced by alibaba MaaS on 2026-08-20 and the thesis/codegen heads were swapped
# for cheaper, faster ones; nothing about the old timing survived.
# At 31 the pool is covered in ONE batch instead of a random 20-of-31 window.
# SLOT COMPOSITION (2026-09-16): the batch is an EQUAL DEAL, not a congruence
# chain — each of the ten categories/*.md files gets max_iterations // 10 slots
# and WILD takes the remainder, so at 31 that is 3 slots each and 4 for wild. The
# old text here listed which residues fired at which i (gap at i=14 and i=29,
# asset at i=4/i=22) and every one of those numbers is dead: the deal assigns the
# family, so a slot exists because it was dealt, not because a modulus landed in
# range. Measured on the first night it ran (39 batches): every family 3/31, wild
# 4/31, all 39 batches full at 31 iterations.
# If this is ever cut again, re-render the schedule: family shares are a function
# of MAX_ITER, because `i` restarts every batch (at 20 every family would get 2
# and wild 2; at 24 every family 2 and wild 6). Keep it a multiple of 10 if you
# care about the shape — the remainder ALL lands on wild, so 25 would be 2 slots
# per family and 7 wild.
# TARGET=MAX_ITER => never early-stop: run the WHOLE batch so all MAX_ITER
# pre-generated thesis ideas get backtested (the thesis batch is one fixed LLM
# call upfront; stopping at the first pass threw the rest of the batch away).
TARGET="$MAX_ITER"
SLEEP_BETWEEN="${SLEEP_BETWEEN:-30}"
GATE_SLEEP="${GATE_SLEEP:-600}"   # how long to wait before re-checking a budget/window hold
# Watchdog thresholds. A batch is killed only when it HANGS — detected as the
# log file going silent for STALE_LIMIT seconds. A slow-but-progressing batch
# keeps writing the log and is left to finish (so it can send its report); a
# batch stuck on a hung network call produces no output and gets killed.
# ABS_LIMIT is a hard backstop in case a batch somehow logs forever.
STALE_LIMIT=900     # 15 min of zero log output = hung
ABS_LIMIT=7200      # 2 h absolute backstop

# launchd redirects our stdout/stderr to launchd_stdout.log / launchd_stderr.log
# with no built-in rotation, so they grow unbounded — launchd_stdout.log hit
# 2.4 GB on 2026-07-24. Every batch's output is already captured in its own
# forever_*.log via `tee`, so these launchd logs are a redundant running
# aggregate and are safe to truncate. launchd holds the fd in append mode, so an
# in-place truncate frees the space immediately and writing continues at EOF.
LAUNCHD_LOG_CAP=$((500 * 1024 * 1024))   # 500 MB per file
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-14}"

# Portable stat helpers: try GNU (-c) first because BSD stat rejects -c with no
# stdout and falls through cleanly to -f, whereas GNU stat treats -f as
# --file-system and prints multi-line filesystem info to stdout before exiting 1.
file_mtime() {
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo "${2:-0}"
}

file_size() {
    stat -c %s "$1" 2>/dev/null || stat -f %z "$1" 2>/dev/null || echo 0
}

cap_launchd_logs() {
    for f in "$LOG_DIR/launchd_stdout.log" "$LOG_DIR/launchd_stderr.log"; do
        [ -f "$f" ] || continue
        sz=$(file_size "$f")
        if [ "$sz" -gt "$LAUNCHD_LOG_CAP" ]; then
            : > "$f"
            echo "[$(date)] Capped $(basename "$f") (was $((sz/1024/1024)) MB)" >&2
        fi
    done
    # Prune old per-batch logs so .auto-research-logs doesn't grow unbounded.
    if [ "$LOG_RETENTION_DAYS" -gt 0 ] 2>/dev/null; then
        find "$LOG_DIR" -maxdepth 1 -type f -name 'forever_*.log' -mtime "+$LOG_RETENTION_DAYS" -delete 2>/dev/null || true
    fi
}

# Ensure user/home env vars are set before sourcing user profile files (preserve caller PATH precedence)
export USER="${USER:-$(whoami 2>/dev/null || echo lich)}"
export LOGNAME="${LOGNAME:-$USER}"
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$USER" 2>/dev/null | cut -d: -f6 || true)"
    [ -z "$HOME" ] && HOME="/Users/$USER"
fi
export HOME
[ -f "$HOME/.config/home-api-env.sh" ] && source "$HOME/.config/home-api-env.sh"
source "$HOME/.zshrc" 2>/dev/null || true
export PATH="$PATH:$HOME/.npm-global/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

# Data-driven generation (fingerprint + exploit slots) is ON by default as of
# 2026-06-18 — the DRIVEN-vs-NORMAL A/B graduated DRIVEN, so there is no per-batch
# toggle. To run another A/B, set AB_TEST_FINGERPRINT=1 (and optionally
# AB_DRIVEN_RATIO) here and restart; the harness is still in auto_research.py.

PIDFILE="$LOG_DIR/run_forever.pid"
LOCKDIR="$LOG_DIR/run_forever.lock"
BATCH_PID=""
WATCHDOG_PID=""
INHIBIT_PID=""
LOOP_SLEEP_PID=""

mkdir -p "$LOG_DIR"

# Background sleep + wait so SIGTERM/SIGINT traps fire immediately instead of
# blocking for up to GATE_SLEEP (600s).
interruptible_sleep() {
    sleep "$1" &
    LOOP_SLEEP_PID=$!
    wait "$LOOP_SLEEP_PID" 2>/dev/null || true
    LOOP_SLEEP_PID=""
}

sleep_inhibit_enabled() {
    case "$(printf '%s' "${AUTO_RESEARCH_PREVENT_SUSPEND:-1}" | tr '[:upper:]' '[:lower:]')" in
        0|false|no|off) return 1 ;;
        *) return 0 ;;
    esac
}

pick_inhibit_python() {
    if [ -x /usr/bin/python3 ]; then
        echo "/usr/bin/python3"
    elif command -v python3 >/dev/null 2>&1; then
        command -v python3
    elif [ -x "$PYTHON" ]; then
        echo "$PYTHON"
    fi
}

# Hold a single continuous sleep/suspend inhibitor across the entire active
# research session (batches AND the SLEEP_BETWEEN gap between them), releasing
# it only when token_budget.py holds the loop (off-window / budget cap) or
# when run_forever.sh exits. Tied to $$ so even SIGKILL releases the lock.
ensure_sleep_inhibit() {
    sleep_inhibit_enabled || return 0
    if [ -n "$INHIBIT_PID" ] && pid_alive "$INHIBIT_PID"; then
        return 0
    fi
    INHIBIT_PID=""
    if command -v caffeinate >/dev/null 2>&1; then
        caffeinate -i -w "$$" >/dev/null 2>&1 &
        INHIBIT_PID=$!
    elif command -v systemd-inhibit >/dev/null 2>&1; then
        local inhibit_py
        inhibit_py=$(pick_inhibit_python)
        if [ -n "$inhibit_py" ] && [ -f "$PROJECT_DIR/sleep_inhibit.py" ]; then
            systemd-inhibit --what=idle:sleep --who="auto-research" \
                --why="Auto-research running (PID $$)" --mode=block \
                "$inhibit_py" "$PROJECT_DIR/sleep_inhibit.py" \
                --hold --watch-pid "$$" --who "auto-research" \
                --why "Auto-research running (PID $$)" \
                >/dev/null 2>&1 &
            INHIBIT_PID=$!
        else
            systemd-inhibit --what=idle:sleep --who="auto-research" \
                --why="Auto-research running (PID $$)" --mode=block \
                tail --pid="$$" -f /dev/null >/dev/null 2>&1 &
            INHIBIT_PID=$!
        fi
    elif [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -f "$PROJECT_DIR/sleep_inhibit.py" ]; then
        local inhibit_py
        inhibit_py=$(pick_inhibit_python)
        if [ -n "$inhibit_py" ]; then
            "$inhibit_py" "$PROJECT_DIR/sleep_inhibit.py" \
                --hold --watch-pid "$$" --who "auto-research" \
                --why "Auto-research running (PID $$)" \
                >/dev/null 2>&1 &
            INHIBIT_PID=$!
        fi
    fi
    if [ -n "$INHIBIT_PID" ]; then
        echo "[$(date)] Sleep inhibit acquired (PID $INHIBIT_PID)"
    fi
}

stop_sleep_inhibit() {
    if [ -n "$INHIBIT_PID" ]; then
        local old_pid="$INHIBIT_PID"
        kill_pid_tree "$old_pid"
        wait "$old_pid" 2>/dev/null || true
        INHIBIT_PID=""
        echo "[$(date)] Sleep inhibit released (PID $old_pid)"
    fi
}

collect_descendants() {
    local parent="$1"
    local child
    for child in $(pgrep -P "$parent" 2>/dev/null || true); do
        echo "$child"
        collect_descendants "$child"
    done
}

pid_alive() {
    kill -0 "$1" 2>/dev/null || return 1
    local st
    st=$(ps -o stat= -p "$1" 2>/dev/null | tr -d '[:space:]')
    case "$st" in
        ""|Z*) return 1 ;;
    esac
    return 0
}

kill_pid_tree() {
    local root_pid="$1"
    [ -n "$root_pid" ] || return 0
    # Snapshot descendants BEFORE signaling so reparenting cannot hide children.
    # Skip `tee` (process substitution child of $BATCH_PID) so buffered shutdown
    # logs flush and `tee` exits naturally on EOF once $root_pid exits.
    local desc="" p comm
    for p in $(collect_descendants "$root_pid"); do
        comm=$(ps -o comm= -p "$p" 2>/dev/null || true)
        case "$comm" in
            *tee) continue ;;
        esac
        desc="$desc $p"
    done
    # Terminate and escalate descendants BEFORE signaling $root_pid so parent's
    # `wait "$BATCH_PID"` cannot unblock and kill the watchdog mid-escalation.
    if [ -n "$desc" ]; then
        for p in $desc; do
            kill "$p" 2>/dev/null || true
        done
        local waited=0 alive
        while [ "$waited" -lt 2 ]; do
            alive=0
            for p in $desc; do
                if pid_alive "$p"; then
                    alive=1
                    break
                fi
            done
            [ "$alive" -eq 0 ] && break
            sleep 1
            waited=$((waited + 1))
        done
        for p in $desc; do
            kill -9 "$p" 2>/dev/null || true
        done
    fi
    kill "$root_pid" 2>/dev/null || true
    local waited=0
    while [ "$waited" -lt 2 ]; do
        if ! pid_alive "$root_pid"; then
            break
        fi
        sleep 1
        waited=$((waited + 1))
    done
    # Sweep any child spawned by $root_pid during its grace window.
    for p in $(collect_descendants "$root_pid"); do
        comm=$(ps -o comm= -p "$p" 2>/dev/null || true)
        case "$comm" in
            *tee) continue ;;
        esac
        kill -9 "$p" 2>/dev/null || true
    done
    kill -9 "$root_pid" 2>/dev/null || true
}

# Atomic lock via mkdir: exit immediately if another live instance owns it.
acquire_lock() {
    if mkdir "$LOCKDIR" 2>/dev/null; then
        echo $$ > "$LOCKDIR/pid.$$" && mv -f "$LOCKDIR/pid.$$" "$LOCKDIR/pid"
        echo $$ > "$PIDFILE"
        return 0
    fi
    local existing_pid
    existing_pid=$(cat "$LOCKDIR/pid" 2>/dev/null || true)
    # Contender may have just created $LOCKDIR and not yet moved pid into place.
    if [ -z "$existing_pid" ]; then
        sleep 1
        existing_pid=$(cat "$LOCKDIR/pid" 2>/dev/null || true)
    fi
    if [ -z "$existing_pid" ]; then
        # Only reclaim an empty lock dir if it is genuinely old (>30s).
        local lock_mtime now
        now=$(date +%s)
        lock_mtime=$(file_mtime "$LOCKDIR" "$now")
        if [ $((now - lock_mtime)) -lt 30 ]; then
            echo "[$(date)] Lock initialization in progress — exiting duplicate." >&2
            return 1
        fi
    elif kill -0 "$existing_pid" 2>/dev/null; then
        echo "[$(date)] Already running (PID $existing_pid) — exiting duplicate." >&2
        return 1
    fi
    # Serialize stale-lock reclamation with a secondary mkdir mutex, then
    # re-check $LOCKDIR/pid inside the mutex so two contenders cannot race to
    # delete each other's freshly acquired live lock.
    local reclaim="$LOCKDIR.reclaim"
    if ! mkdir "$reclaim" 2>/dev/null; then
        # Clear an abandoned reclaim dir only if >30s old (e.g. SIGKILL mid-reclaim).
        local r_mtime r_now
        r_now=$(date +%s)
        r_mtime=$(file_mtime "$reclaim" "$r_now")
        if [ $((r_now - r_mtime)) -lt 30 ] || ! rmdir "$reclaim" 2>/dev/null || ! mkdir "$reclaim" 2>/dev/null; then
            echo "[$(date)] Lock contention — exiting duplicate." >&2
            return 1
        fi
    fi
    local rc=1
    existing_pid=$(cat "$LOCKDIR/pid" 2>/dev/null || true)
    if [ -z "$existing_pid" ] && [ -d "$LOCKDIR" ]; then
        local lock_mtime2 now2
        now2=$(date +%s)
        lock_mtime2=$(file_mtime "$LOCKDIR" "$now2")
        if [ $((now2 - lock_mtime2)) -lt 30 ]; then
            echo "[$(date)] Lock initialization in progress — exiting duplicate." >&2
            rmdir "$reclaim" 2>/dev/null || true
            return 1
        fi
    fi
    if [ -n "$existing_pid" ] && kill -0 "$existing_pid" 2>/dev/null; then
        echo "[$(date)] Already running (PID $existing_pid) — exiting duplicate." >&2
    else
        rm -rf "$LOCKDIR"
        if mkdir "$LOCKDIR" 2>/dev/null; then
            echo $$ > "$LOCKDIR/pid.$$" && mv -f "$LOCKDIR/pid.$$" "$LOCKDIR/pid"
            echo $$ > "$PIDFILE"
            rc=0
        fi
    fi
    rmdir "$reclaim" 2>/dev/null || true
    return "$rc"
}

cleanup_on_exit() {
    # Stop active watchdog/batch/inhibitor/sleep BEFORE releasing the lock so a
    # restarted supervisor can never run concurrently with a surviving batch.
    if [ -n "$LOOP_SLEEP_PID" ]; then
        kill "$LOOP_SLEEP_PID" 2>/dev/null || true
        LOOP_SLEEP_PID=""
    fi
    if [ -n "$WATCHDOG_PID" ]; then
        kill_pid_tree "$WATCHDOG_PID"
        WATCHDOG_PID=""
    fi
    if [ -n "$BATCH_PID" ]; then
        kill_pid_tree "$BATCH_PID"
        BATCH_PID=""
    fi
    stop_sleep_inhibit
    if [ "$(cat "$LOCKDIR/pid" 2>/dev/null)" = "$$" ]; then
        rm -rf "$LOCKDIR"
    fi
    if [ "$(cat "$PIDFILE" 2>/dev/null)" = "$$" ]; then
        rm -f "$PIDFILE"
    fi
}

acquire_lock || exit 1
trap cleanup_on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "=== Auto Research 24/7 Loop started at $(date) ==="
echo "Max iter per batch: $MAX_ITER | Target: $TARGET"

# Push the current code/DB/OANDA-cache snapshot to the ds81 validation worker.
# Incremental rsync; failure is non-fatal (remote validation falls back local).
if [ "${SKIP_DS81_SYNC:-0}" != "1" ] && [ -x "$PROJECT_DIR/scripts/ds81_research_sync.sh" ]; then
    "$PROJECT_DIR/scripts/ds81_research_sync.sh" >> "$LOG_DIR/ds81_sync.log" 2>&1 || true
fi

while true; do
    # Self-terminate if a newer instance has taken ownership of the lock
    if [ "$(cat "$LOCKDIR/pid" 2>/dev/null)" != "$$" ]; then
        echo "[$(date)] Lock owned by another instance — exiting stale loop." >&2
        exit 1
    fi

    cap_launchd_logs   # keep the unrotated launchd stdout/stderr logs bounded

    # Token budget gate. Measured 2026-08-22: this loop burns ~1.2M tokens/hour
    # against a ~14.6M/week plan, so running it around the clock is ~14x over
    # budget. scripts/token_budget.py holds the loop when the rolling cap is
    # reached or we are outside RESEARCH_WINDOW (both configured in .env).
    # It fails OPEN: if the gate itself errors, research continues rather than
    # silently stopping forever.
    if [ -x "$PYTHON" ] && [ -f "$PROJECT_DIR/scripts/token_budget.py" ]; then
        GATE=$("$PYTHON" "$PROJECT_DIR/scripts/token_budget.py" 2>&1)
        GATE_RC=$?
        if [ "$GATE_RC" -eq 1 ]; then
            stop_sleep_inhibit
            echo "[$(date)] $GATE — holding ${GATE_SLEEP}s" >&2
            interruptible_sleep "$GATE_SLEEP"
            continue
        fi
        echo "[$(date)] budget $GATE"
    fi

    # Keep the machine awake continuously while the research window is open —
    # including across the SLEEP_BETWEEN gap between consecutive batches — and
    # only release when token_budget.py holds (above) or on exit.
    ensure_sleep_inhibit

    TIMESTAMP=$(date +%Y%m%d_%H%M%S)
    LOG_FILE="$LOG_DIR/forever_${TIMESTAMP}.log"

    echo "[$(date)] Starting batch..." | tee -a "$LOG_FILE"

    # Launch Python directly so $BATCH_PID IS auto_research.py (not tee or an
    # inhibitor wrapper). This avoids reparenting races and collateral tee
    # kills during watchdog cleanup. Export AUTO_RESEARCH_SLEEP_INHIBITED=1
    # when our session inhibitor is active so auto_research.py does not spawn
    # a redundant per-batch inhibitor.
    AUTO_RESEARCH_SLEEP_INHIBITED="${INHIBIT_PID:+1}" \
    PYTHONUNBUFFERED=1 \
    "$PYTHON" -u "$PROJECT_DIR/auto_research.py" \
        --max-iter "$MAX_ITER" \
        --target "$TARGET" \
        > >(tee -a "$LOG_FILE") 2>&1 &
    BATCH_PID=$!

    # Watchdog: kill the batch only when it HANGS. A hung batch (stuck network
    # call) stops writing the log; a slow-but-progressing batch keeps writing.
    # Kill on STALE_LIMIT of log silence, or ABS_LIMIT total as a backstop.
    (
        batch_started=$(date +%s)
        while kill -0 "$BATCH_PID" 2>/dev/null; do
            sleep 120 &
            SLEEP_PID=$!
            wait "$SLEEP_PID" 2>/dev/null || break
            now=$(date +%s)
            if [ -f "$LOG_FILE" ]; then
                last_mod=$(file_mtime "$LOG_FILE" "$batch_started")
                if [ $((now - last_mod)) -gt "$STALE_LIMIT" ]; then
                    echo "[$(date)] Watchdog: no log output for ${STALE_LIMIT}s — batch hung, killing." | tee -a "$LOG_FILE"
                    kill_pid_tree "$BATCH_PID"
                    break
                fi
            fi
            if [ $((now - batch_started)) -gt "$ABS_LIMIT" ]; then
                echo "[$(date)] Watchdog: batch exceeded ${ABS_LIMIT}s hard cap — killing." | tee -a "$LOG_FILE"
                kill_pid_tree "$BATCH_PID"
                break
            fi
        done
    ) &
    WATCHDOG_PID=$!

    wait "$BATCH_PID" 2>/dev/null || true
    BATCH_PID=""
    kill_pid_tree "$WATCHDOG_PID"
    wait "$WATCHDOG_PID" 2>/dev/null || true
    WATCHDOG_PID=""

    echo "[$(date)] Batch done. Sleeping ${SLEEP_BETWEEN}s before next batch..." | tee -a "$LOG_FILE"
    interruptible_sleep "$SLEEP_BETWEEN"
done
