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
# Hourly intraday trigger (trade_intraday_now at :02 every UTC hour).
INTRADAY_PASS_WARN_HOURS = 1.5
INTRADAY_PASS_FAIL_HOURS = 2.5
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


def _check_intraday_pass(snap, now):
    checks = []
    intra_tfs = [t.strip().upper() for t in (snap.get('INTRADAY_TFS') or '').split(',')
                 if t.strip().upper() in ('H4', 'H1')]
    if not intra_tfs:
        return checks
    ireceipt = _b64json(snap.get('LAST_INTRADAY_PASS_B64'))
    tf_label = ','.join(sorted(set(intra_tfs)))
    if not ireceipt:
        up_h = _pod_uptime_hours(snap, now)
        if up_h is not None and up_h < PASS_GRACE_HOURS:
            checks.append(Check('intraday pass', UNKNOWN,
                                f'book has {tf_label} sleeves; no intraday receipt yet '
                                f'(pod is only {up_h:.1f}h old)'))
        else:
            checks.append(Check('intraday pass', FAIL,
                                f'book has {tf_label} sleeves but there is NO '
                                f'last_intraday_pass.json — install the hourly cron '
                                f'(scripts/ds81_install_cron.sh)'))
        return checks
    if not ireceipt.get('ok', False):
        checks.append(Check('intraday pass', FAIL,
                            f"last intraday pass ({tf_label}) FAILED: "
                            f"{ireceipt.get('error')!r} "
                            f"(finished {ireceipt.get('finished')})"))
    ifinished = _parse_dt(ireceipt.get('finished'))
    if ifinished is None:
        checks.append(Check('intraday pass', UNKNOWN,
                            f"unparseable intraday receipt finished="
                            f"{ireceipt.get('finished')!r}"))
        return checks
    iage_h = (now - ifinished).total_seconds() / 3600.0
    if iage_h > INTRADAY_PASS_FAIL_HOURS:
        checks.append(Check('intraday pass', FAIL,
                            f'last intraday pass ({tf_label}) finished '
                            f'{iage_h:.1f}h ago (>{INTRADAY_PASS_FAIL_HOURS:.1f}h) '
                            f'— hourly intraday trigger missed'))
    elif iage_h > INTRADAY_PASS_WARN_HOURS:
        checks.append(Check('intraday pass', WARN,
                            f'last intraday pass ({tf_label}) finished '
                            f'{iage_h:.1f}h ago (>{INTRADAY_PASS_WARN_HOURS:.1f}h)'))
    elif ireceipt.get('ok', False):
        checks.append(Check('intraday pass', OK,
                            f'last intraday pass ({tf_label}) finished '
                            f'{iage_h:.1f}h ago and reported ok'))
    return checks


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

    intra_present = str(snap.get('INTRADAY_NOW_PRESENT', '')).strip() == '1'
    if intra_present:
        imtime = _int(snap.get('INTRADAY_NOW_MTIME'), 0) or 0
        iage_min = (now.timestamp() - imtime) / 60.0 if imtime else None
        if iage_min is not None and iage_min > TRIGGER_STUCK_MINUTES:
            checks.append(Check('intraday trigger', FAIL,
                                f'a trade_intraday_now trigger has sat unconsumed for '
                                f'{iage_min:.0f} min (the loop polls every 60s) — '
                                f'the runner is wedged or dead'))
        else:
            checks.append(Check('intraday trigger', WARN,
                                'an intraday trigger is pending and young — a pass is '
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
        return checks + _check_intraday_pass(snap, now)

    if not receipt.get('ok', False):
        checks.append(Check('pass', FAIL,
                            f"the last pass FAILED: {receipt.get('error')!r} "
                            f"(finished {receipt.get('finished')})"))
    finished = _parse_dt(receipt.get('finished'))
    if finished is None:
        checks.append(Check('pass', UNKNOWN,
                            f"unparseable receipt finished={receipt.get('finished')!r}"))
        return checks + _check_intraday_pass(snap, now)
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
    return checks + _check_intraday_pass(snap, now)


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


def probe_auth(script=INTERLOCK, timeout=90):
    """-> (log_read, reason). Unlike book_watch.probe_broker_auth this separates
    'read the log, no rejection' from 'could not read the log at all', because a
    heartbeat that reports a clean check it never ran is worse than no heartbeat.

    The verdict is imported, not copied: book_watch.auth_reject_line already
    knows that a rejection followed by a new `authenticated account` is a
    recovery, not an outage."""
    if not os.path.exists(script):
        return False, None
    try:
        p = subprocess.run(['bash', script, 'logs'], cwd=ROOT, timeout=timeout,
                           capture_output=True, text=True)
    except Exception:
        return False, None
    log = (p.stdout or '').replace('\r', '')
    if not log.strip():
        return False, None
    return True, book_watch.auth_reject_line(log)


def probe_auth_docker():
    """Same contract as probe_auth: (log_read, reason). Local log, no ssh."""
    log = docker_logs()
    if not log.strip():
        return False, None
    return True, book_watch.auth_reject_line(log)

def check_auth(now, script=INTERLOCK, timeout=90, probe=None):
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
    return [Check('ctrader (exec)', OK, 'no broker rejection in the pod log')]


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


def _read_intraday_tfs_local(data_dir):
    """Comma-separated sorted intraday timeframes (H1/H4) in paper_trading."""
    db_path = os.path.join(data_dir, 'pipeline.db')
    if not os.path.exists(db_path):
        return ''
    try:
        import sqlite3
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
        try:
            tfs = sorted({
                (r[0] or '').strip().upper()
                for r in con.execute(
                    "SELECT timeframe FROM strategies WHERE status='paper_trading'"
                )
                if (r[0] or '').strip().upper() in ('H4', 'H1')
            })
            return ','.join(tfs)
        finally:
            con.close()
    except Exception:
        return ''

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

    itrig = os.path.join(DATA_DIR, 'trade_intraday_now')
    snap['INTRADAY_NOW_PRESENT'] = '1' if os.path.exists(itrig) else '0'
    snap['INTRADAY_NOW_MTIME'] = str(int(os.path.getmtime(itrig))) if os.path.exists(itrig) else '0'

    ireceipt = os.path.join(DATA_DIR, 'last_intraday_pass.json')
    if os.path.exists(ireceipt):
        snap['LAST_INTRADAY_PASS_B64'] = base64.b64encode(open(ireceipt, 'rb').read()).decode()
    else:
        snap['LAST_INTRADAY_PASS_B64'] = 'NONE'

    snap['INTRADAY_TFS'] = _read_intraday_tfs_local(DATA_DIR)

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
            Check('oanda (data)', UNKNOWN, 'not read'),
            Check('limits', UNKNOWN, 'not read'),
            Check('calendar', UNKNOWN, 'not read')]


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


def collect_checks(snap, now, auth_probe=None):
    checks = []
    checks += check_pod(snap, now)
    checks += check_runner(snap)
    checks += check_pass(snap, now)
    checks += check_guard(snap, now)
    checks += check_auth(now, probe=auth_probe)
    checks += check_oanda(snap)
    checks += check_limits(snap)
    checks += check_calendar(now)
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
        else:
            snap, error = run_probe(timeout=args.timeout)
            auth_probe = probe_auth
    except KeyboardInterrupt:
        return 130
    checks = unknown_checks(error) if error else collect_checks(snap, now, auth_probe)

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
