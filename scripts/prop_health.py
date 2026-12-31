#!/usr/bin/env python3
"""4-hourly health check for the Zeabur PROP pod, reported through Telegram.

WHY THIS EXISTS. `scripts/book_watch.py` already runs every 4 hours and watches
the book and the drawdown breaker, but it is deliberately ALERT-ONLY: it says
nothing when everything is fine, and it never asks whether the pod itself is
alive. That leaves two blind spots, both of which have already cost real money
somewhere in this project's history:

  * A pod that is up but NOT TRADING looks identical to a healthy one from the
    outside. The runner is `RUNNER_MODE=cron`: it places no orders on boot and
    waits on /data/trade_now, so a green pod proves nothing. The durable evidence
    is the `last_pass.json` receipt (fix_runner._write_receipt) and its AGE —
    "the pass never ran" and "it ran and blew up" are indistinguishable without
    it because pod logs retain only ~3h.
  * A health checker that silently stops running is indistinguishable from a
    healthy system. So this does not stay quiet: it messages EVERY run, with the
    all-clear when there is one. Silence from this job is itself a signal.

WHAT IT CHECKS
  1. pod     — deployment ready and the pod in phase Running (restarts surfaced)
  2. runner  — exactly one fix_runner process (two would double the book blind)
  3. pass    — last_pass.json age/ok, and no unconsumed trade_now trigger
  4. guard   — the drawdown breaker ARMED and still sampling
  5. ctrader (exec) — the broker has not rejected the pod's credentials
  6. oanda (data)   — the pod's PRICE source answers, from inside the pod
  7. limits  — daily/total drawdown against the prop limits the breaker fires on

EXECUTION AND DATA ARE DIFFERENT DEPENDENCIES. Only execution is cTrader; every
signal, and the live prices behind the software stop check, come from OANDA
(fix_runner.py:30). A correct cTrader auth with a dead OANDA feed still means no
entries and blind stops, so the two are checked and reported separately.

The guard and broker-auth JUDGEMENT is imported from book_watch rather than
re-derived: its thresholds (guard_stale_seconds, _AUTH_REJECT_MARKERS) are the
product of three separate silent failures and must not be allowed to drift.

    ./venv/bin/python scripts/prop_health.py             # check + Telegram
    ./venv/bin/python scripts/prop_health.py --dry-run   # print only, send nothing
"""
import argparse
import base64
import html
import json
import os
import re
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import book_watch                      # reused judgement: guard + broker auth
import env_loader

env_loader.load_env()                  # launchd has no shell; .env must be read here

INTERLOCK = os.path.join(HERE, 'ds81_probe.sh')

# --- ds81 docker source (production since 2026-12-01) -----------------------
# The runner is a container on this host and /srv/ctrader/data IS its volume, so
# the probe reads files directly instead of a kubectl round trip. Values are
# overridable so a test can point at a fixture directory.
DATA_DIR = os.environ.get('PROP_DATA_DIR', '/srv/ctrader/data')
ENV_FILE = os.environ.get('PROP_ENV_FILE', '/srv/ctrader/env')
CONTAINER = os.environ.get('PROP_CONTAINER', 'ctrader-runner')

OK, WARN, FAIL, UNKNOWN = 'OK', 'WARN', 'FAIL', 'UNKNOWN'
Check = namedtuple('Check', 'name status detail')

# The host cron fires the pass in the 01:00 UTC hour (ds81_install_cron.sh),
# so a healthy receipt ages just under 24h between passes. 26h allows for a late
# trigger; past 30h an entire daily pass has been missed.
PASS_WARN_HOURS = 26.0
PASS_FAIL_HOURS = 30.0
# The wait loop polls every TRIGGER_POLL (60s), so a trigger still sitting on disk
# after ten minutes means the loop is wedged or the process is dead.
TRIGGER_STUCK_MINUTES = 10.0
# FRED projects the next high-impact release dates only weeks to months ahead, so
# the calendar inside the runner has to be refreshed continuously (the daily
# fred_refresh cron). When it runs dry, every `news` sleeve gates on
# days_to_event<=2 that can never be true and goes flat — silently, looking like
# discipline. That is how six of the 38 deployed sleeves sat idle for months.
# 10 days is enough warning to renew the feed before the last known date passes.
CALENDAR_WARN_HORIZON_DAYS = 10
# A receipt cannot exist before the pod has been up long enough to be asked for a
# pass; below this an absent receipt is "too new to judge", not a failure.
PASS_GRACE_HOURS = 2.0
# A legitimately shut index (e.g. DE30 at 01:15 UTC) opens ~6h later; anything
# still sitting in deferred_actions.json past 12h missed its session or is stuck.
DEFER_WARN_HOURS = 12.0
# Unresolved order rejections in the recent log tail: 1-2 may be a transient
# session edge, >= 3 means the drain/retry loop is hitting a persistent wall.
ORDER_REJECT_FAIL_COUNT = 3
# Broker reject codes that are immediately actionable even on the first reject.
_CRITICAL_ORDER_REJECT_CODES = ('TRADING_DISABLED', 'NOT_ENOUGH_MONEY', 'INVALID_VOLUME')

_RE_ORDER_REJECT = re.compile(
    r'\[ctrader\]\s+(\S+)\s+order\s+REJECTED:\s*(\S+)(.*)'
)
_RE_CLOSE_REJECT = re.compile(
    r'\[ctrader\]\s+close\s+(\S+)\s+REJECTED:\s*(.+)'
)
_RE_DEFER_FAIL = re.compile(
    r'\[defer\]\s+(\S+)\s+(\S+)\s+(ENTRY|CLOSE)\s+FAILED'
)
_RE_DEFER_CLEAR = re.compile(
    r'\[defer\]\s+(\S+)\s+(\S+)\s+(?:DRAINED|already holds|position already gone)'
)
_RE_DEFER_DROP = re.compile(
    r'\[defer\]\s+(\S+)\s+(?:intent from broker day .*? superseded|no longer in the book)'
)
_RE_PASS_ENTRY_FAIL = re.compile(
    r'^\s*([a-z0-9_]+)\s+([A-Z0-9_]+)\s+sig\s+.*(?:ENTRY FAILED|CLOSE FAILED)'
)
_RE_STOP_CRITICAL = re.compile(r'POSITION IS BARE|BROKER STOP FAILED')


# ---------------------------------------------------------------------------
# parsing the health-probe line protocol
# ---------------------------------------------------------------------------

def _b64json(value):
    if not value or value == 'NONE':
        return None
    try:
        return json.loads(base64.b64decode(value).decode('utf-8', 'replace'))
    except Exception:
        return None


def _int(value, default=None):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _float(value, default=None):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def parse_probe(text):
    """KEY=value lines -> a snapshot dict. ENV_* collapses under 'env'; repeated
    GUARD_FILE/GUARD_B64 pairs collect into 'guards' keyed by filename."""
    snap = {'env': {}, 'guards': {}}
    pending = None
    for raw in (text or '').replace('\r', '').splitlines():
        if '=' not in raw:
            continue
        key, _, value = raw.partition('=')
        key, value = key.strip(), value.strip()
        if not key:
            continue
        if key.startswith('ENV_'):
            snap['env'][key[4:]] = value
        elif key == 'GUARD_FILE':
            pending = value
        elif key == 'GUARD_B64':
            if pending:
                snap['guards'][pending] = _b64json(value)
            pending = None
        else:
            snap[key] = value
    return snap


def parse_pods(value):
    """'name|phase|restarts|startTime;...' -> [dict]. One pod per ';' chunk."""
    pods = []
    for chunk in (value or '').split(';'):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split('|')
        if len(parts) < 4:
            continue
        pods.append({'name': parts[0], 'phase': parts[1],
                     'restarts': _int(parts[2], 0) or 0, 'started': parts[3]})
    return pods


def _venue(snap):
    env = snap.get('env') or {}
    return (env.get('PROP_GUARD_VENUE') or env.get('VENUE') or '').strip().lower()


def pick_guard_state(snap):
    """The guard names its state file by venue, so pick the one this pod writes.

    A venue change leaves the OLD file on the volume; reading the wrong one would
    report another venue's drawdown as this book's."""
    guards = {k: v for k, v in (snap.get('guards') or {}).items() if isinstance(v, dict)}
    if not guards:
        return None
    venue = _venue(snap)
    want = ('prop_guard_state.json' if not venue or venue == 'oanda'
            else f'prop_guard_state_{venue}.json')
    return guards.get(want) or guards[sorted(guards)[-1]]


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------

def check_pod(snap, now):
    desired = _int(snap.get('DEPLOY_DESIRED'))
    ready = _int(snap.get('DEPLOY_READY'), 0) or 0
    pods = parse_pods(snap.get('POD_JSON'))
    running = [p for p in pods if p['phase'] == 'Running']
    if desired is None:
        err = (snap.get('DEPLOY_ERR') or '').strip()
        # NOT UNKNOWN when the object is simply GONE. A Zeabur auto-suspend deletes
        # the Deployment (2026-11-07: crash loop -> suspended CRASHED -> nothing
        # running, nothing consuming the trigger, guard frozen), and that reported
        # as a question mark for 22h. "I could not ask" and "there is nothing left
        # to ask" must not read the same.
        if 'not found' in err.lower():
            return [Check('pod', FAIL,
                          'the Deployment no longer exists — Zeabur dropped it '
                          '(usually an auto-suspend after a crash loop). Nothing is '
                          'running the book. Check the service status and redeploy.')]
        return [Check('pod', UNKNOWN, 'the deployment did not report spec.replicas')]
    if desired == 0:
        # NOT a hard failure: `zeabur_interlock.sh on` deliberately scales to 0
        # before a push. But if it stays 0 the prop book is simply not trading, so
        # it must never read as OK.
        return [Check('pod', WARN,
                      'deployment is scaled to 0 — expected ONLY inside an '
                      'interlock/deploy (zeabur_interlock.sh on/off). While it '
                      'stays 0 the prop book is NOT trading.')]
    if ready < 1 or not running:
        seen = ', '.join(f"{p['name'].split('-')[-1]}:{p['phase']}" for p in pods) or 'no pods'
        return [Check('pod', FAIL,
                      f'DESIRED={desired} READY={ready}, pods [{seen}] — the prop '
                      f'runner is NOT up')]
    restarts = max(p['restarts'] for p in pods)
    detail = f'Running {ready}/{desired}'
    started = _parse_dt(running[0]['started'])
    if started:
        up_h = (now - started).total_seconds() / 3600.0
        detail += f', up {up_h / 24:.1f}d' if up_h >= 24 else f', up {up_h:.1f}h'
    detail += f', restarts {restarts}'
    # RestartCount is cumulative: warn only while the restarts are recent, or a
    # single recovered incident pages every 4h forever (ds81 2026-12-17).
    if restarts > 2 and (started is None or up_h < 8):
        return [Check('pod', WARN, detail + ' — repeated restarts; read the pod log')]
    return [Check('pod', OK, detail)]


def check_runner(snap):
    count = _int(snap.get('FIX_RUNNER_PROCS'))
    if count is None:
        return [Check('runner', UNKNOWN, 'could not read the fix_runner process count')]
    if count == 0:
        return [Check('runner', FAIL,
                      'NO fix_runner process is running — nothing can consume a '
                      'trade trigger or enforce a stop')]
    if count > 1:
        return [Check('runner', FAIL,
                      f'{count} fix_runner processes — exactly ONE may run per '
                      f'broker account; two trade it blind to each other and '
                      f'double the book')]
    return [Check('runner', OK, '1 fix_runner process')]


def _pod_uptime_hours(snap, now):
    pods = parse_pods(snap.get('POD_JSON'))
    for pod in pods:
        started = _parse_dt(pod.get('started'))
        if started:
            return (now - started).total_seconds() / 3600.0
    return None


def check_pass(snap, now):
    checks = []
    present = str(snap.get('TRADE_NOW_PRESENT', '')).strip() == '1'
    if present:
        mtime = _int(snap.get('TRADE_NOW_MTIME'), 0) or 0
        age_min = (now.timestamp() - mtime) / 60.0 if mtime else None
        if age_min is not None and age_min > TRIGGER_STUCK_MINUTES:
            checks.append(Check('trigger', FAIL,
                                f'a trade_now trigger has sat unconsumed for '
                                f'{age_min:.0f} min (the loop polls every 60s) — '
                                f'the runner is wedged or dead'))
        else:
            checks.append(Check('trigger', WARN,
                                'a trade trigger is pending and young — a pass is '
                                'in flight right now'))

    mode = (snap.get('env', {}).get('RUNNER_MODE') or '').strip().lower()
    if mode != 'cron':
        checks.append(Check('pass', UNKNOWN,
                            f"RUNNER_MODE={mode or 'unset'} — last_pass.json is "
                            f"written only by the cron-triggered path, so its age "
                            f"is not a heartbeat on this pod"))
        return checks

    receipt = _b64json(snap.get('LAST_PASS_B64'))
    if not receipt:
        up_h = _pod_uptime_hours(snap, now)
        if up_h is not None and up_h < PASS_GRACE_HOURS:
            checks.append(Check('pass', UNKNOWN,
                                f'no pass receipt yet, but the pod is only '
                                f'{up_h:.1f}h old'))
        else:
            checks.append(Check('pass', FAIL,
                                'RUNNER_MODE=cron but there is NO pass receipt on '
                                'the volume — no trigger has ever been consumed. '
                                'Check that the host cron is installed '
                                '(zeabur_interlock.sh cron-show)'))
        return checks

    if not receipt.get('ok', False):
        checks.append(Check('pass', FAIL,
                            f"the last pass FAILED: {receipt.get('error')!r} "
                            f"(finished {receipt.get('finished')})"))
    finished = _parse_dt(receipt.get('finished'))
    if finished is None:
        checks.append(Check('pass', UNKNOWN,
                            f"unparseable receipt finished={receipt.get('finished')!r}"))
        return checks
    age_h = (now - finished).total_seconds() / 3600.0
    if age_h > PASS_FAIL_HOURS:
        checks.append(Check('pass', FAIL,
                            f'last pass finished {age_h:.1f}h ago '
                            f'(>{PASS_FAIL_HOURS:.0f}h) — a daily pass has been missed'))
    elif age_h > PASS_WARN_HOURS:
        checks.append(Check('pass', WARN,
                            f'last pass finished {age_h:.1f}h ago '
                            f'(>{PASS_WARN_HOURS:.0f}h) — later than the daily '
                            f'trigger should leave it'))
    elif receipt.get('ok', False):
        checks.append(Check('pass', OK, f'last pass finished {age_h:.1f}h ago and reported ok'))
    return checks


def check_guard(snap, now):
    """Reuses book_watch's threshold and verdict, so the two cannot disagree."""
    env = snap.get('env', {})
    raw = env.get('PROP_GUARD_HALT')
    armed = None if raw in (None, 'UNSET', '') else raw.strip() == '1'
    every = _int(env.get('PROP_GUARD_EVERY'))
    guard = pick_guard_state(snap)
    last = guard.get('last_updated') if guard else None
    if armed is None and last is None:
        return [Check('guard', UNKNOWN,
                      'the pod reported neither PROP_GUARD_HALT nor a guard state file')]
    max_age = book_watch.guard_stale_seconds(every)
    findings = book_watch.guard_findings(armed, last, None, now, max_age)
    if findings:
        return [Check('guard', FAIL, detail) for _, _, _, detail in findings]
    return [Check('guard', OK,
                  f'ARMED, last sampled {last} (stale threshold {max_age / 60:.0f} min)')]


def read_pod_log(script=INTERLOCK, timeout=90):
    """Fetch container log text via the probe script (returns None if unreadable)."""
    if not os.path.exists(script):
        return None
    try:
        p = subprocess.run(['bash', script, 'logs'], cwd=ROOT, timeout=timeout,
                           capture_output=True, text=True)
    except Exception:
        return None
    log = (p.stdout or '').replace('\r', '')
    return log if log.strip() else None


def probe_auth(script=INTERLOCK, timeout=90):
    """-> (log_read, reason). Unlike book_watch.probe_broker_auth this separates
    'read the log, no rejection' from 'could not read the log at all', because a
    heartbeat that reports a clean check it never ran is worse than no heartbeat.

    The verdict is imported, not copied: book_watch.auth_reject_line already
    knows that a rejection followed by a new `authenticated account` is a
    recovery, not an outage."""
    log = read_pod_log(script=script, timeout=timeout)
    if log is None:
        return False, None
    return True, book_watch.auth_reject_line(log)


def probe_auth_docker():
    """Same contract as probe_auth: (log_read, reason). Local log, no ssh."""
    log = docker_logs()
    if not log.strip():
        return False, None
    return True, book_watch.auth_reject_line(log)

def check_auth(now, script=INTERLOCK, timeout=90, probe=None, log=None):
    if log is not None:
        seen, reason = (bool(log.strip()), book_watch.auth_reject_line(log))
    else:
        if probe is None:
            probe = (lambda: probe_auth(script, timeout))
        seen, reason = probe()
    if not seen:
        return [Check('ctrader (exec)', UNKNOWN,
                      'the pod log could not be read — broker auth is UNVERIFIED, '
                      'which is not the same as clean')]
    findings = book_watch.broker_auth_findings(reason, now)
    if findings:
        return [Check('ctrader (exec)', FAIL, findings[0][3])]
    return [Check('ctrader (exec)', OK, 'no broker auth rejection in the pod log')]


def parse_order_rejects(log):
    """Parse unresolved broker order/close/stop rejections from the runner log.

    Walks chronologically so a later `[defer] <sid> <inst> DRAINED` clears earlier
    rejections for that sleeve/instrument. Returns a dict with:
      order_rejects: {inst: {'code': str, 'detail': str, 'count': int}}
      close_rejects: {pos_id: {'why': str, 'count': int}}
      defer_fails:   {sid: {'inst': str, 'kind': str, 'count': int}}
      critical:      [str]  (bare position / broker stop failures)
    """
    order_rejects = {}
    close_rejects = {}
    defer_fails = {}
    critical = []
    for raw in (log or '').replace('\r', '').splitlines():
        line = raw.strip()
        if not line:
            continue
        if _RE_STOP_CRITICAL.search(line):
            critical.append(line[:180])
        m = _RE_DEFER_CLEAR.search(line)
        if m:
            sid, inst = m.group(1), m.group(2)
            defer_fails.pop(sid, None)
            order_rejects.pop(inst, None)
            continue
        m = _RE_DEFER_DROP.search(line)
        if m:
            dropped = defer_fails.pop(m.group(1), None)
            if dropped and 'no longer in the book' in line:
                # A retired sleeve's pre-reload broker rejects must not keep
                # paging after the sleeve leaves the book.
                order_rejects.pop(dropped['inst'], None)
            continue
        m = _RE_ORDER_REJECT.search(line)
        if m:
            inst, code, rest = m.group(1), m.group(2), (m.group(3) or '').strip()
            rec = order_rejects.get(inst)
            if rec is None:
                order_rejects[inst] = {'code': code, 'detail': rest[:120], 'count': 1}
            else:
                rec['code'] = code
                rec['detail'] = rest[:120]
                rec['count'] += 1
            continue
        m = _RE_CLOSE_REJECT.search(line)
        if m:
            pos_id, why = m.group(1), m.group(2).strip()
            rec = close_rejects.get(pos_id)
            if rec is None:
                close_rejects[pos_id] = {'why': why[:120], 'count': 1}
            else:
                rec['why'] = why[:120]
                rec['count'] += 1
            continue
        m = _RE_DEFER_FAIL.search(line)
        if m:
            sid, inst, kind = m.group(1), m.group(2), m.group(3)
            rec = defer_fails.get(sid)
            if rec is None:
                defer_fails[sid] = {'inst': inst, 'kind': kind, 'count': 1}
            else:
                rec['kind'] = kind
                rec['count'] += 1
            continue
        m = _RE_PASS_ENTRY_FAIL.search(line)
        if m:
            sid, inst = m.group(1), m.group(2)
            rec = defer_fails.get(sid)
            if rec is None:
                defer_fails[sid] = {'inst': inst, 'kind': 'PASS', 'count': 1}
            else:
                rec['count'] += 1
    return {
        'order_rejects': order_rejects,
        'close_rejects': close_rejects,
        'defer_fails': defer_fails,
        'critical': critical,
    }


def check_order_rejects(log):
    """Surface broker-side order/close/stop rejections that auth checks ignore.

    2026-12-31: CN50_USD returned `order REJECTED: TRADING_DISABLED` 400+ times
    while `ctrader (exec)` stayed green because it only matched auth-token errors.
    """
    if log is None or not str(log).strip():
        return [Check('orders', UNKNOWN,
                      'the pod log could not be read — order rejections are UNVERIFIED')]
    parsed = parse_order_rejects(log)
    parts = []
    fail = False
    if parsed['critical']:
        fail = True
        parts.append(f'STOP/BARE: {parsed["critical"][-1]}')
    for pos_id, info in sorted(parsed['close_rejects'].items()):
        fail = True
        parts.append(f'close {pos_id} REJECTED ({info["why"]}, x{info["count"]})')
    for inst, info in sorted(parsed['order_rejects'].items()):
        code = info['code']
        cnt = info['count']
        if code in _CRITICAL_ORDER_REJECT_CODES or cnt >= ORDER_REJECT_FAIL_COUNT:
            fail = True
        parts.append(f'{inst} {code} (x{cnt})')
    # Mention failing sleeves when not already covered by an order_reject line,
    # or attach sleeve names so operators know which sleeve is blocked.
    for sid, info in sorted(parsed['defer_fails'].items()):
        if info['count'] >= ORDER_REJECT_FAIL_COUNT or info['inst'] in parsed['order_rejects']:
            fail = True
        parts.append(f'{sid} {info["kind"]} FAILED (x{info["count"]})')
    if not parts:
        return [Check('orders', OK, 'no unresolved order rejections in the pod log')]
    detail = '; '.join(parts[:6])
    if len(parts) > 6:
        detail += f' (+{len(parts) - 6} more)'
    return [Check('orders', FAIL if fail else WARN, detail)]


def check_deferred(snap, now, log=None):
    """Inspect deferred_actions.json for stuck or actively failing queued intents."""
    raw = snap.get('DEFERRED_B64')
    if not raw or raw == 'NONE':
        return [Check('deferred', OK, 'no pending deferred orders')]
    q = _b64json(raw)
    if q is None:
        return [Check('deferred', UNKNOWN, 'deferred_actions.json could not be parsed')]
    if not isinstance(q, dict) or not q:
        return [Check('deferred', OK, 'no pending deferred orders')]

    parsed = parse_order_rejects(log) if log else {'order_rejects': {}, 'defer_fails': {}}
    failing = []
    stale = []
    waiting = []
    for sid, entry in sorted(q.items()):
        if not isinstance(entry, dict):
            continue
        inst = entry.get('inst') or '?'
        kind = entry.get('kind') or '?'
        created = _parse_dt(entry.get('created'))
        age_h = ((now - created).total_seconds() / 3600.0) if created else None
        age_s = f'{age_h:.1f}h' if age_h is not None else '?h'
        is_failing = (sid in parsed['defer_fails']) or (inst in parsed['order_rejects'])
        if is_failing:
            code = (parsed['order_rejects'].get(inst) or {}).get('code')
            why = f', {code}' if code else ', failing in log'
            failing.append(f'{sid} ({inst} {kind}, age {age_s}{why})')
        elif age_h is not None and age_h >= DEFER_WARN_HOURS:
            stale.append(f'{sid} ({inst} {kind}, age {age_s})')
        else:
            waiting.append(f'{sid} ({inst} {kind}, age {age_s})')

    if failing:
        return [Check('deferred', FAIL,
                      f'{len(failing)} deferred order(s) failing: ' + '; '.join(failing[:4]))]
    if stale:
        return [Check('deferred', WARN,
                      f'{len(stale)} deferred order(s) stuck >={DEFER_WARN_HOURS:.0f}h: '
                      + '; '.join(stale[:4]))]
    if waiting:
        return [Check('deferred', OK,
                      f'{len(waiting)} waiting for session open: ' + '; '.join(waiting[:4]))]
    return [Check('deferred', OK, 'no pending deferred orders')]


def check_oanda(snap):
    """OANDA is the pod's DATA source, and it is a different dependency from the
    cTrader execution venue: correct broker auth plus a dead OANDA feed still
    means no signals and no live prices for the software stop check.

    The probe runs INSIDE the pod (health-probe exec), so it tests the pod's own
    egress and its own token. The last-bar age is reported but never failed on:
    FX is shut at weekends, where an old newest bar is correct rather than a fault.
    """
    status = (snap.get('OANDA_STATUS') or '').strip()
    last = snap.get('OANDA_LAST')
    err = snap.get('OANDA_ERROR')
    if status == 'OK':
        return [Check('oanda (data)', OK,
                      'reachable' + (f', last H1 bar {last}' if last else ''))]
    if status == 'EMPTY':
        return [Check('oanda (data)', WARN,
                      'OANDA answered 200 but returned no candles — check the '
                      'token and the instrument')]
    if status == 'NOT_CONFIGURED':
        return [Check('oanda (data)', FAIL,
                      'OANDA_API_TOKEN is not set in the pod — the runner has no '
                      'price data at all')]
    if status == 'UNREACHABLE':
        return [Check('oanda (data)', UNKNOWN,
                      'could not exec into the pod to test OANDA')]
    if status == 'FAIL':
        return [Check('oanda (data)', FAIL,
                      f'OANDA refused or was unreachable from the pod: {err} — '
                      f'signals cannot be evaluated and the live-price stop '
                      f'checks go blind on a cache miss')]
    return [Check('oanda (data)', UNKNOWN, 'no OANDA probe result came back')]


def _limit_check(name, used, limit, fraction, what):
    if limit is None or limit <= 0:
        return Check(name, UNKNOWN, 'the pod did not report this limit')
    if used is None:
        return Check(name, UNKNOWN, 'the guard state does not carry this drawdown')
    if used >= limit:
        return Check(name, FAIL,
                     f'{what} {used:.2%} has reached the {limit:.1%} limit — the '
                     f'breaker flattens here')
    if used >= limit * fraction:
        return Check(name, WARN,
                     f'{what} {used:.2%} is past {fraction:.0%} of the {limit:.1%} '
                     f'limit (the breaker halts at {limit * fraction:.2%})')
    return Check(name, OK, f'{what} {used:.2%} of the {limit:.1%} limit')


def check_limits(snap):
    guard = pick_guard_state(snap)
    if not guard:
        return [Check('limits', UNKNOWN,
                      'no guard state on the volume — drawdown is unreadable')]
    env = snap.get('env', {})
    daily_limit = _float(env.get('PROP_DAILY_DD_LIMIT'), 0.03)
    total_limit = _float(env.get('PROP_TOTAL_DD_LIMIT'), 0.10)
    fraction = _float(env.get('PROP_HALT_FRACTION'), 0.80)

    anchor = _float(guard.get('day_anchor_nav'))
    low = _float(guard.get('day_low_nav'))
    daily_used = abs((low - anchor) / anchor) if anchor and low else None

    max_total = _float(guard.get('max_total_dd'))
    checks = [_limit_check('daily DD', daily_used, daily_limit, fraction,
                           "today's intraday move"),
              _limit_check('total DD', abs(max_total) if max_total is not None else None,
                           total_limit, fraction, 'worst peak-to-trough')]

    nav = _float(guard.get('last_nav'))
    start = _float(guard.get('start_nav'))
    if nav is not None:
        detail = f'NAV {nav:,.2f}'
        if start:
            detail += f' vs start {start:,.2f} ({(nav - start) / start:+.2%})'
        peak = _float(guard.get('peak_nav'))
        if peak:
            detail += f', peak {peak:,.2f}'
        checks.append(Check('nav', OK, detail))
    return checks


CALENDAR_PROBE = (
    'import sqlite3\n'
    'c = sqlite3.connect("/app/macro_data.db")\n'
    'row = c.execute("select max(date) from fred_release_dates").fetchone()\n'
    'print(row[0] if row and row[0] else "")\n'
)

def check_calendar(now):
    """The FRED release calendar inside the runner — `news` sleeves are dead without it.

    Reads the container's own macro_data.db, not the host's: the file lives in the
    image/container layer and is what fix_runner actually injects from.
    """
    ok, out, err = _docker('exec', CONTAINER, 'python', '-c', CALENDAR_PROBE, timeout=30)
    if not ok:
        return [Check('calendar', UNKNOWN,
                      'could not read the release calendar from the runner: '
                      f'{(err or "").strip()[:120]}')]
    raw = out.strip()
    if not raw:
        return [Check('calendar', FAIL,
                      'the runner has NO fred_release_dates rows — every news '
                      'sleeve gates on days_to_event and is trading flat. '
                      'Refresh: docker exec ctrader-runner python -c '
                      '"import fred_events; print(fred_events.refresh_release_dates())"')]
    try:
        last = datetime.fromisoformat(raw).date()
    except ValueError:
        return [Check('calendar', UNKNOWN, f'unparseable calendar horizon {raw!r}')]
    horizon = (last - now.date()).days
    if horizon < 0:
        return [Check('calendar', FAIL,
                      f'the release calendar EXPIRED on {last} ({-horizon}d ago) — '
                      f'news sleeves have been flat since then')]
    if horizon < CALENDAR_WARN_HORIZON_DAYS:
        return [Check('calendar', WARN,
                      f'release calendar ends {last} (+{horizon}d) — the refresh '
                      f'must land before then or the news sleeves go flat')]
    return [Check('calendar', OK, f'release calendar runs to {last} (+{horizon}d)')]


# Read-only signal-vs-state parity check run inside the container. NEVER opens a
# cTrader session (a second auth evicts the live runner); reads only SQLite, JSON
# state files, and OANDA candles (deduplicated per (inst, tf)). Evaluates at
# last_pass.json["finished"] so a check between broker midnight (22:00Z) and the
# 01:15Z daily pass never false-alarms on the un-run bar.
PARITY_PROBE = r'''
import json, os, sys
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import fix_runner as fr
import prop_guard as pg
from data_fetcher import get_candles_date_range
from supplementary_data import inject_supplementary_data

def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

data_dir = os.path.dirname(os.path.realpath('/app/fix_runner_state.json'))
receipt = _load(os.path.join(data_dir, 'last_pass.json'), {})
pass_ts = receipt.get('finished') or receipt.get('started')
if pass_ts:
    ref_now = datetime.fromisoformat(str(pass_ts).replace('Z', '+00:00'))
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
else:
    ref_now = datetime.now(timezone.utc)

halt = _load(os.path.join(data_dir, 'trading_halt.json'), None)
if halt and fr.halt_is_active(halt, pg._trading_day(ref_now)):
    print('PARITY_JSON=' + json.dumps({
        'checked': 0, 'halted': halt.get('kind', 'halt'),
        'mismatches': [], 'deferred': [], 'errors': [],
    }))
    sys.exit(0)

sleeves, _ = fr.load_sleeves()
state = _load(os.path.join(data_dir, 'fix_runner_state.json'), {})
deferred = _load(os.path.join(data_dir, 'deferred_actions.json'), {})
flat_sids = set()
for fname in ('roll_flat_state.json', 'weekend_flat_state.json'):
    latch = _load(os.path.join(data_dir, fname), {})
    if isinstance(latch, dict) and latch.get('closed') and not latch.get('reopened'):
        reopened = set(latch.get('reopened_sids') or [])
        flat_sids.update(set(latch.get('closed') or []) - reopened)

ref_date = pg.broker_now(ref_now).date()
end = (ref_date - timedelta(days=1)).strftime('%Y-%m-%d')
cache = {}
mismatches = []
deferred_list = []
errors = []

for s in sleeves:
    sid, inst, tf = s['sid'], s['inst'], s['tf']
    st = state.get(sid, fr.FLAT())
    try:
        key = (inst, tf)
        if key not in cache:
            start = ('2015-01-01' if tf == 'W'
                     else (ref_date - timedelta(days=1825)).strftime('%Y-%m-%d'))
            base = get_candles_date_range(inst, start, end, granularity=tf).reset_index(drop=True)
            base['date'] = pd.to_datetime(base['date'])
            cache[key] = (base, start)
        base, start = cache[key]
        df = base.copy()
        if s['arch'] != 'standard':
            df = inject_supplementary_data(df, s['arch'], inst, s['instrument2'], start, end, tf)
        sig_arr = np.asarray(s['fn'](df, s['params'])).astype(float)
        sig = int(np.sign(sig_arr[-1]))
        wrong_open = bool(st.get('pos_id')) and int(st.get('side') or 0) != sig
        needs_act = fr.acts_on_signal(sig, st) or wrong_open
        if needs_act:
            if sid in deferred:
                deferred_list.append(sid)
            elif sid in flat_sids:
                pass
            else:
                mismatches.append({
                    'sid': sid, 'inst': inst, 'calc': sig,
                    'state_sig': st.get('signal'), 'side': st.get('side'),
                    'pos_id': st.get('pos_id'),
                })
    except Exception as exc:
        errors.append({'sid': sid, 'err': str(exc)[:100]})

print('PARITY_JSON=' + json.dumps({
    'checked': len(sleeves), 'halted': None,
    'mismatches': mismatches, 'deferred': deferred_list, 'errors': errors,
}))
'''


def probe_parity_docker():
    """-> (payload_dict, error_str). Runs PARITY_PROBE inside the container."""
    ok, out, err = _docker('exec', CONTAINER, 'python', '-c', PARITY_PROBE, timeout=120)
    if not ok:
        return None, f'could not run signal parity probe: {(err or "").strip()[:120]}'
    for line in reversed((out or '').splitlines()):
        if line.startswith('PARITY_JSON='):
            try:
                return json.loads(line.split('=', 1)[1]), None
            except Exception as exc:
                return None, f'unparseable parity JSON: {exc}'
    return None, 'parity probe returned no PARITY_JSON line'


def check_parity(snap, now, probe=None):
    """Compare recomputed strategy signals at last_pass against fix_runner_state.json."""
    if probe is None:
        probe = probe_parity_docker
    payload, err = probe()
    if err or not isinstance(payload, dict):
        return [Check('parity', UNKNOWN, err or 'parity probe returned no data')]
    if payload.get('halted'):
        return [Check('parity', OK,
                      f'trading halt active ({payload["halted"]}) — entry parity paused')]
    checked = int(payload.get('checked') or 0)
    mismatches = payload.get('mismatches') or []
    deferred = payload.get('deferred') or []
    errors = payload.get('errors') or []
    if mismatches:
        items = [f'{m["sid"]} ({m["inst"]} want {m["calc"]:+d}, state sig={m["state_sig"]} side={m["side"]})'
                 for m in mismatches[:4]]
        more = f' (+{len(mismatches) - 4} more)' if len(mismatches) > 4 else ''
        return [Check('parity', FAIL,
                      f'{len(mismatches)}/{checked} sleeve(s) drifted from strategy signals: '
                      + '; '.join(items) + more)]
    if errors:
        items = [f'{e["sid"]} ({e["err"]})' for e in errors[:3]]
        return [Check('parity', WARN,
                      f'{len(errors)}/{checked} sleeve(s) failed signal recompute: '
                      + '; '.join(items))]
    if deferred:
        return [Check('parity', OK,
                      f'{checked - len(deferred)}/{checked} match pass signals '
                      f'({len(deferred)} deferred: {", ".join(deferred[:3])})')]
    return [Check('parity', OK, f'{checked}/{checked} sleeves match pass signals')]

# ---------------------------------------------------------------------------
# ds81 docker source
# ---------------------------------------------------------------------------
def _docker(*args, timeout=90):
    """-> (ok, stdout, stderr). Cron runs this as root, so no `sg docker` wrapper."""
    try:
        p = subprocess.run(['docker', *args], timeout=timeout,
                           capture_output=True, text=True)
    except Exception as exc:
        return False, '', repr(exc)
    return p.returncode == 0, p.stdout, p.stderr

def read_env_file(path=None):
    env = {}
    try:
        for line in open(path or ENV_FILE):
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            env[k.strip()] = v
    except OSError:
        pass
    return env

def docker_logs(tail=500):
    ok, out, _ = _docker('logs', '--tail', str(tail), CONTAINER)
    return out if ok else ''

# Runs INSIDE the container, so it tests the runner's own egress and its own token
# rather than this host's. Same two-attempt shape as zeabur_interlock.sh
# health-probe (a 504 from OANDA's edge is not a dead price feed).
OANDA_PROBE = (
    'import os, time, requests, data_fetcher as df\n'
    'tok = os.getenv("OANDA_API_TOKEN", "")\n'
    'if not tok:\n'
    '    print("OANDA_STATUS=NOT_CONFIGURED")\n'
    'else:\n'
    '    try:\n'
    '        r = None\n'
    '        for attempt in (1, 2):\n'
    '            r = requests.get(df.OANDA_BASE_URL + "/v3/instruments/EUR_USD/candles",\n'
    '                             params={"granularity": "H1", "count": 2},\n'
    '                             headers={"Authorization": "Bearer " + tok}, timeout=15)\n'
    '            if r.status_code == 200 or attempt == 2:\n'
    '                break\n'
    '            time.sleep(3)\n'
    '        if r.status_code != 200:\n'
    '            print("OANDA_STATUS=FAIL")\n'
    '            print("OANDA_ERROR=HTTP %d %s" % (r.status_code,\n'
    '                  r.text[:120].replace(chr(10), " ")))\n'
    '        else:\n'
    '            c = r.json().get("candles", [])\n'
    '            print("OANDA_STATUS=" + ("OK" if c else "EMPTY"))\n'
    '            if c:\n'
    '                print("OANDA_LAST=" + str(c[-1].get("time", "")))\n'
    '    except Exception as e:\n'
    '        print("OANDA_STATUS=FAIL")\n'
    '        print("OANDA_ERROR=" + str(e)[:160])\n'
)

def docker_snapshot():
    """-> (snap, error). Same keys the health-probe line protocol emits, read locally."""
    ok, out, err = _docker('inspect', CONTAINER)
    if not ok:
        why = 'no such container' if 'No such' in (err or '') else (err or '').strip()[:120]
        return None, f'container {CONTAINER} cannot be inspected ({why})'
    info = json.loads(out)[0]
    st = info.get('State') or {}
    running = bool(st.get('Running'))
    snap = {
        'DEPLOY_DESIRED': '1',
        'DEPLOY_READY': '1' if running else '0',
        'DEPLOY_AVAILABLE': '1' if running else '0',
        'DEPLOY_ERR': 'NONE',
        # docker says 'running'; check_pod keys on the k8s phase name 'Running'.
        'POD_JSON': '|'.join([CONTAINER, 'Running' if running else 'Stopped',
                              str(info.get('RestartCount', 0)),
                              st.get('StartedAt') or '']),
        'DATA_DIR': DATA_DIR,
        'env': {k: (v or 'UNSET') for k, v in read_env_file().items()},
        'guards': {},
    }
    if running:
        ok, procs, _ = _docker(
            # skips its own pid: this very command line CONTAINS the needle, so a
            # naive count reports 2 and pages "two runners, book is doubling".
            'exec', CONTAINER, 'python', '-c',
            'import glob,os;os.getpid and print(sum("fix_runner.py" in open(f,"rb")'
            '.read().decode("utf8","ignore") for f in glob.glob("/proc/[0-9]*/cmdline")'
            ' if f != "/proc/%d/cmdline" % os.getpid()))', timeout=30)
        snap['FIX_RUNNER_PROCS'] = procs.strip() if ok else ''
    else:
        snap['FIX_RUNNER_PROCS'] = '0'

    trig = os.path.join(DATA_DIR, 'trade_now')
    snap['TRADE_NOW_PRESENT'] = '1' if os.path.exists(trig) else '0'
    snap['TRADE_NOW_MTIME'] = str(int(os.path.getmtime(trig))) if os.path.exists(trig) else '0'

    receipt = os.path.join(DATA_DIR, 'last_pass.json')
    if os.path.exists(receipt):
        snap['LAST_PASS_B64'] = base64.b64encode(open(receipt, 'rb').read()).decode()
    else:
        snap['LAST_PASS_B64'] = 'NONE'

    defer_path = os.path.join(DATA_DIR, 'deferred_actions.json')
    if os.path.exists(defer_path):
        snap['DEFERRED_B64'] = base64.b64encode(open(defer_path, 'rb').read()).decode()
    else:
        snap['DEFERRED_B64'] = 'NONE'

    for name in sorted(os.listdir(DATA_DIR)) if os.path.isdir(DATA_DIR) else []:
        if name.startswith('prop_guard_state') and name.endswith('.json'):
            snap['guards'][name] = _b64json(
                base64.b64encode(open(os.path.join(DATA_DIR, name), 'rb').read()).decode())

    if running:
        ok, out, _ = _docker('exec', CONTAINER, 'python', '-c', OANDA_PROBE, timeout=90)
        for line in (out if ok else '').splitlines():
            if line.startswith(('OANDA_STATUS=', 'OANDA_ERROR=', 'OANDA_LAST=')):
                k, _, v = line.partition('=')
                snap[k] = v
        snap.setdefault('OANDA_STATUS', 'UNREACHABLE')
    else:
        snap['OANDA_STATUS'] = 'UNREACHABLE'
    return snap, None



# ---------------------------------------------------------------------------
# assembly, rendering, delivery
# ---------------------------------------------------------------------------

def unknown_checks(reason):
    return [Check('pod', UNKNOWN, reason),
            Check('runner', UNKNOWN, 'not read'),
            Check('pass', UNKNOWN, 'not read'),
            Check('guard', UNKNOWN, 'not read'),
            Check('ctrader (exec)', UNKNOWN, 'not read'),
            Check('orders', UNKNOWN, 'not read'),
            Check('deferred', UNKNOWN, 'not read'),
            Check('oanda (data)', UNKNOWN, 'not read'),
            Check('limits', UNKNOWN, 'not read'),
            Check('calendar', UNKNOWN, 'not read'),
            Check('parity', UNKNOWN, 'not read')]


ICONS = {OK: '✅', WARN: '⚠️', FAIL: '❌', UNKNOWN: '❓'}


def render(checks, now, label='Zeabur'):
    fails = [c for c in checks if c.status == FAIL]
    warns = [c for c in checks if c.status in (WARN, UNKNOWN)]
    if fails:
        header = f'🚨 <b>Prop {label} health — {len(fails)} FAILED</b>'
    elif warns:
        header = f'⚠️ <b>Prop {label} health — {len(warns)} to look at</b>'
    else:
        header = f'🩺 <b>Prop {label} health — OK</b>'
    lines = [header, now.strftime('%Y-%m-%d %H:%M UTC'), '']
    for c in checks:
        lines.append(f'{ICONS[c.status]} <b>{c.name}</b>: '
                     f'{html.escape(str(c.detail), quote=False)}')
    if fails:
        lines += ['', 'The prop book trades real money. Go and look.']
    return '\n'.join(lines)


def run_probe(script=INTERLOCK, timeout=180):
    """-> (snapshot, error). error is set only when no snapshot came back at all."""
    if not os.path.exists(script):
        return None, f'no interlock script at {script} — not the ops machine?'
    try:
        p = subprocess.run(['bash', script, 'health-probe'], cwd=ROOT,
                           timeout=timeout, capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        return None, f'the pod probe timed out after {timeout}s'
    except Exception as exc:
        return None, f'the pod probe failed: {exc!r}'
    out = (p.stdout or '').replace('\r', '')
    if 'HEALTH_NOW=' not in out:
        why = _first_error_line(p)
        return None, ('could not read the pod — no health snapshot came back'
                      + (f' ({why})' if why else ''))
    return parse_probe(out), None


def _first_error_line(proc):
    """Pull one human-readable reason out of an expect/ssh failure.

    expect prints its Tcl traceback after the message, so the LAST line is a
    fragment of the spawn command ('    -o LogLevel=ERROR ...') and the useful
    sentence is the FIRST one."""
    for stream in (proc.stderr or '', proc.stdout or ''):
        for line in stream.replace('\r', '').splitlines():
            line = line.strip()
            if not line or line.startswith(('"', 'while ', 'invoked from')):
                continue
            return line[:160]
    return None


def collect_checks(snap, now, auth_probe=None, log_reader=None, parity_probe=None,
                   check_parity_enabled=True):
    log = None
    if log_reader is not None:
        log = log_reader()
    checks = []
    checks += check_pod(snap, now)
    checks += check_runner(snap)
    checks += check_pass(snap, now)
    checks += check_guard(snap, now)
    if log_reader is not None:
        checks += check_auth(now, log=log)
        checks += check_order_rejects(log)
        checks += check_deferred(snap, now, log=log)
    else:
        checks += check_auth(now, probe=auth_probe)
        checks += check_deferred(snap, now)
    checks += check_oanda(snap)
    checks += check_limits(snap)
    checks += check_calendar(now)
    if check_parity_enabled and (parity_probe is not None or log_reader is not None):
        checks += check_parity(snap, now, probe=parity_probe)
    return checks


def send(text):
    """The existing Telegram notification path (telegram_bot.notify_html)."""
    try:
        from telegram_bot import notify_html
    except Exception as exc:
        print(f'WARNING: telegram_bot unavailable: {exc}', file=sys.stderr)
        return False
    try:
        return bool(notify_html(text))
    except Exception as exc:
        print(f'WARNING: telegram send failed: {exc}', file=sys.stderr)
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--dry-run', action='store_true',
                    help='print the report, send nothing')
    ap.add_argument('--source', choices=('docker', 'zeabur'), default='docker',
                    help='docker = the ds81 container and its volume (production); '
                         'zeabur = the standby pod, probed over ssh (default docker)')
    ap.add_argument('--timeout', type=int, default=180,
                    help='seconds to wait for the remote pod probe (zeabur only)')
    ap.add_argument('--skip-parity', action='store_true',
                    help='skip live OANDA signal-vs-state parity check')
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    try:
        if args.source == 'docker':
            # Guard for a job left loaded on the WRONG host (the Mac launchd copy
            # after the 2026-12-01 cutover): no volume here means this checker does
            # not own the book, which is not an outage and must not page as one.
            if not os.path.isdir(DATA_DIR):
                print(f'prop_health: {DATA_DIR} absent — this host does not run the '
                      f'prop runner. The ds81 container is checked by the ds81 cron job.')
                return 0
            snap, error = docker_snapshot()
            auth_probe = probe_auth_docker
            log_reader = lambda: docker_logs(tail=600) or None
            parity_probe = probe_parity_docker
        else:
            snap, error = run_probe(timeout=args.timeout)
            auth_probe = probe_auth
            log_reader = read_pod_log
            parity_probe = None
    except KeyboardInterrupt:
        return 130
    checks = (unknown_checks(error) if error else
              collect_checks(snap, now, auth_probe=auth_probe, log_reader=log_reader,
                             parity_probe=parity_probe,
                             check_parity_enabled=(args.source == 'docker' and not args.skip_parity)))

    report = render(checks, now, 'ds81' if args.source == 'docker' else 'Zeabur')
    print(report)

    if args.dry_run:
        print('\n(dry run — nothing sent)')
    else:
        sent = send(report)
        print('\n[telegram sent]' if sent else
              '\n[telegram NOT sent — check token/chat env]')

    return 1 if any(c.status == FAIL for c in checks) else 0


if __name__ == '__main__':
    sys.exit(main())
