"""The 4-hourly prop-Zeabur health check must fail LOUDLY and never falsely pass.

The two failures this guards against, both of which have happened in this
project in other forms:

  * A green pod is not a trading pod. The runner is RUNNER_MODE=cron and places
    nothing on boot, so "pod Running" alone says nothing. The verdict has to come
    from the last_pass.json receipt, and a missing/failed/stale receipt must not
    be allowed to read as healthy.
  * A health checker must not report a clean check it never ran. An unreadable
    probe is UNKNOWN, never OK — the whole point of messaging every run is that
    silence and blindness are distinguishable.

The guard/auth verdicts are imported from book_watch, so these tests pin that the
import is wired and the thresholds are applied, not a re-implementation of them.
"""
import base64
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prop_health as ph  # noqa: E402

NOW = datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc)


def _b64(obj):
    return base64.b64encode(json.dumps(obj).encode()).decode()


def _probe(**over):
    """A healthy baseline snapshot, with fields overridable per test."""
    env = {
        'VENUE': 'ctrader', 'RUNNER_MODE': 'cron', 'TRIGGER_POLL': '60',
        'PROP_GUARD_HALT': '1', 'PROP_GUARD_EVERY': '1',
        'PROP_DAILY_DD_LIMIT': '0.03', 'PROP_TOTAL_DD_LIMIT': '0.10',
        'PROP_HALT_FRACTION': '0.80', 'PROP_START_BALANCE': '100000',
    }
    env.update(over.pop('env', {}))
    fields = {
        'HEALTH_NOW': str(int(NOW.timestamp())),
        'DEPLOY_DESIRED': '1', 'DEPLOY_READY': '1', 'DEPLOY_AVAILABLE': '1',
        'POD_JSON': 'service-abc-xyz|Running|0|2026-09-04T12:00:00Z;',
        'FIX_RUNNER_PROCS': '1',
        'TRADE_NOW_PRESENT': '0', 'TRADE_NOW_MTIME': '0',
        'OANDA_STATUS': 'OK', 'OANDA_LAST': '2026-09-16T09:00:00.000000000Z',
        'LAST_PASS_B64': _b64({'started': '2026-09-16T00:15:00Z',
                               'finished': '2026-09-16T00:19:00Z',
                               'ok': True, 'error': None}),
        'GUARD_FILE': 'prop_guard_state_ctrader.json',
        'GUARD_B64': _b64({'day': '2026-09-16', 'day_anchor_nav': 100000.0,
                           'day_low_nav': 99800.0, 'last_nav': 99900.0,
                           'max_total_dd': -0.004, 'peak_nav': 100100.0,
                           'start_nav': 99500.0,
                           'last_updated': '2026-09-16T09:59:00+00:00'}),
    }
    fields.update(over)
    lines = [f'{k}={v}' for k, v in fields.items() if k not in ('env', 'guards')]
    snap = ph.parse_probe('\n'.join(lines))
    snap['env'].update(env)
    return snap


def _by_name(checks, name):
    return next(c for c in checks if c.name == name)


# --- parsing ---------------------------------------------------------------

def test_parse_probe_reads_env_and_guard_pairs():
    snap = _probe()
    assert snap['env']['RUNNER_MODE'] == 'cron'
    assert snap['guards']['prop_guard_state_ctrader.json']['last_nav'] == 99900.0


def test_parse_probe_none_receipt_is_none():
    snap = _probe(LAST_PASS_B64='NONE')
    assert ph._b64json(snap['LAST_PASS_B64']) is None


def test_parse_probe_tolerates_a_corrupt_b64():
    snap = _probe(GUARD_B64='not-base64!!')
    assert snap['guards']['prop_guard_state_ctrader.json'] is None


# --- pod -------------------------------------------------------------------

def test_pod_running_is_ok():
    assert _by_name(ph.check_pod(_probe(), NOW), 'pod').status == ph.OK


def test_scaled_to_zero_is_warn_never_ok():
    """The interlock scales to 0 on purpose; that must not read as healthy."""
    c = _by_name(ph.check_pod(_probe(DEPLOY_DESIRED='0', DEPLOY_READY='0'), NOW), 'pod')
    assert c.status == ph.WARN
    assert 'not trading' in c.detail.lower() or 'NOT trading' in c.detail


def test_pod_not_running_fails():
    snap = _probe(DEPLOY_READY='0',
                  POD_JSON='service-abc-xyz|CrashLoopBackOff|5|2026-09-16T09:00:00Z;')
    assert _by_name(ph.check_pod(snap, NOW), 'pod').status == ph.FAIL


def test_deleted_deployment_fails_not_unknown():
    """Zeabur auto-suspend DELETES the Deployment. That must read as dead, not '?'."""
    snap = _probe(DEPLOY_DESIRED='UNKNOWN', DEPLOY_READY='0', DEPLOY_AVAILABLE='0',
                  POD_JSON='',
                  DEPLOY_ERR='Error from server (NotFound): deployments.apps '
                             '"service-6a602739536b84a1337cc4bc" not found')
    c = _by_name(ph.check_pod(snap, NOW), 'pod')
    assert c.status == ph.FAIL and 'no longer exists' in c.detail

def test_unreadable_deployment_stays_unknown():
    """kubectl failing to ANSWER is not evidence that the book is down."""
    snap = _probe(DEPLOY_DESIRED='UNKNOWN', DEPLOY_READY='0', DEPLOY_AVAILABLE='0',
                  POD_JSON='', DEPLOY_ERR='sudo: a password is required')
    assert _by_name(ph.check_pod(snap, NOW), 'pod').status == ph.UNKNOWN

def test_repeated_restarts_warn_when_recent():
    snap = _probe(POD_JSON='service-abc-xyz|Running|7|2026-09-16T08:00:00Z;')
    assert _by_name(ph.check_pod(snap, NOW), 'pod').status == ph.WARN


def test_repeated_restarts_warn_when_start_time_unknown():
    snap = _probe(POD_JSON='service-abc-xyz|Running|7|;')
    assert _by_name(ph.check_pod(snap, NOW), 'pod').status == ph.WARN


def test_old_recovered_restarts_do_not_page_forever():
    """RestartCount is cumulative; after 8h of clean uptime it stops warning."""
    snap = _probe(POD_JSON='service-abc-xyz|Running|7|2026-09-04T12:00:00Z;')
    assert _by_name(ph.check_pod(snap, NOW), 'pod').status == ph.OK


# --- runner ----------------------------------------------------------------

def test_no_runner_process_fails():
    assert _by_name(ph.check_runner(_probe(FIX_RUNNER_PROCS='0')), 'runner').status == ph.FAIL


def test_two_runners_fail():
    """Two runners on one broker account trade it blind to each other."""
    c = _by_name(ph.check_runner(_probe(FIX_RUNNER_PROCS='2')), 'runner')
    assert c.status == ph.FAIL and 'ONE' in c.detail


def test_one_runner_is_ok():
    assert _by_name(ph.check_runner(_probe()), 'runner').status == ph.OK


# --- pass receipt ----------------------------------------------------------

def test_fresh_ok_receipt_is_ok():
    assert _by_name(ph.check_pass(_probe(), NOW), 'pass').status == ph.OK


def test_failed_receipt_fails():
    snap = _probe(LAST_PASS_B64=_b64(
        {'started': '2026-09-16T00:15:00Z', 'finished': '2026-09-16T00:17:00Z',
         'ok': False, 'error': 'CTraderError("boom")'}))
    c = _by_name(ph.check_pass(snap, NOW), 'pass')
    assert c.status == ph.FAIL and 'FAILED' in c.detail


def test_stale_receipt_fails():
    snap = _probe(LAST_PASS_B64=_b64(
        {'started': '2026-09-14T00:15:00Z', 'finished': '2026-09-14T00:19:00Z',
         'ok': True, 'error': None}))
    assert _by_name(ph.check_pass(snap, NOW), 'pass').status == ph.FAIL


def test_missing_receipt_on_an_old_pod_fails():
    """No receipt after the pod has been up a while = no trigger ever consumed."""
    snap = _probe(LAST_PASS_B64='NONE')
    c = _by_name(ph.check_pass(snap, NOW), 'pass')
    assert c.status == ph.FAIL and 'NO pass receipt' in c.detail


def test_missing_receipt_on_a_young_pod_is_unknown():
    snap = _probe(LAST_PASS_B64='NONE',
                  POD_JSON='service-abc-xyz|Running|0|2026-09-16T09:30:00Z;')
    assert _by_name(ph.check_pass(snap, NOW), 'pass').status == ph.UNKNOWN


def test_stuck_trigger_fails():
    snap = _probe(TRADE_NOW_PRESENT='1',
                  TRADE_NOW_MTIME=str(int(NOW.timestamp()) - 3600))
    c = _by_name(ph.check_pass(snap, NOW), 'trigger')
    assert c.status == ph.FAIL and 'unconsumed' in c.detail


def test_non_cron_mode_pass_is_unknown_not_ok():
    """Without cron there is no receipt to age, so the heartbeat is inapplicable."""
    snap = _probe(env={'RUNNER_MODE': ''}, LAST_PASS_B64='NONE')
    assert _by_name(ph.check_pass(snap, NOW), 'pass').status == ph.UNKNOWN


# --- guard (reuses book_watch) ---------------------------------------------

def test_guard_armed_and_fresh_is_ok():
    assert _by_name(ph.check_guard(_probe(), NOW), 'guard').status == ph.OK


def test_guard_unarmed_fails():
    c = _by_name(ph.check_guard(_probe(env={'PROP_GUARD_HALT': '0'}), NOW), 'guard')
    assert c.status == ph.FAIL and 'DISARMED' in c.detail


def test_guard_stale_fails():
    snap = _probe(GUARD_B64=_b64({'last_updated': '2026-09-16T06:00:00+00:00'}))
    assert _by_name(ph.check_guard(snap, NOW), 'guard').status == ph.FAIL


def test_guard_missing_state_and_env_is_unknown():
    snap = _probe(env={'PROP_GUARD_HALT': 'UNSET'}, GUARD_B64='NONE')
    assert _by_name(ph.check_guard(snap, NOW), 'guard').status == ph.UNKNOWN


# --- drawdown limits -------------------------------------------------------

def test_daily_dd_breach_fails():
    snap = _probe(GUARD_B64=_b64({'day_anchor_nav': 100000.0, 'day_low_nav': 96000.0,
                                  'max_total_dd': -0.004}))
    assert _by_name(ph.check_limits(snap), 'daily DD').status == ph.FAIL


def test_daily_dd_near_the_halt_warns():
    # 2.5% against a 3% limit with PROP_HALT_FRACTION=0.80 -> halt at 2.4%.
    snap = _probe(GUARD_B64=_b64({'day_anchor_nav': 100000.0, 'day_low_nav': 97500.0,
                                  'max_total_dd': -0.004}))
    assert _by_name(ph.check_limits(snap), 'daily DD').status == ph.WARN


def test_total_dd_breach_fails():
    snap = _probe(GUARD_B64=_b64({'day_anchor_nav': 100000.0, 'day_low_nav': 99900.0,
                                  'max_total_dd': -0.12}))
    assert _by_name(ph.check_limits(snap), 'total DD').status == ph.FAIL


def test_guard_state_picks_the_pod_venue_file():
    """A stale other-venue file on the volume must never be read as this book's."""
    snap = ph.parse_probe('\n'.join([
        'ENV_VENUE=ctrader',
        'GUARD_FILE=prop_guard_state.json', 'GUARD_B64=' + _b64({'last_nav': 1.0}),
        'GUARD_FILE=prop_guard_state_ctrader.json', 'GUARD_B64=' + _b64({'last_nav': 2.0}),
    ]))
    assert ph.pick_guard_state(snap)['last_nav'] == 2.0


# --- auth (reuses book_watch markers, but distinguishes unreadable) ---------

def _script(tmp_path, body):
    p = Path(tmp_path) / 'fake_interlock.sh'
    p.write_text('#!/bin/bash\n' + body)
    return str(p)


def test_auth_rejection_fails(tmp_path):
    script = _script(tmp_path, 'echo "ctrader auth failed: CH_ACCESS_TOKEN_INVALID"\n')
    assert ph.check_auth(NOW, script=script)[0].status == ph.FAIL


def test_auth_clean_log_is_ok(tmp_path):
    script = _script(tmp_path, 'echo "pass complete, 22 sleeves"\n')
    assert ph.check_auth(NOW, script=script)[0].status == ph.OK


def test_unreadable_log_is_unknown_not_ok(tmp_path):
    """A clean-looking check that never ran is the failure mode this forbids."""
    script = _script(tmp_path, 'true\n')
    assert ph.check_auth(NOW, script=script)[0].status == ph.UNKNOWN


# --- oanda: the DATA source, a different dependency from cTrader execution ---

def test_oanda_reachable_is_ok():
    c = _by_name(ph.check_oanda(_probe(OANDA_STATUS='OK',
                                       OANDA_LAST='2026-09-16T09:00:00.000000000Z')), 'oanda (data)')
    assert c.status == ph.OK and '2026-09-16T09:00' in c.detail


def test_oanda_rejection_fails():
    """cTrader auth can be perfect while the price feed is dead."""
    snap = _probe(OANDA_STATUS='FAIL', OANDA_ERROR='HTTP 401 {"errorMessage":"Invalid token"}')
    c = _by_name(ph.check_oanda(snap), 'oanda (data)')
    assert c.status == ph.FAIL and 'Invalid token' in c.detail


def test_oanda_missing_token_fails():
    assert _by_name(ph.check_oanda(_probe(OANDA_STATUS='NOT_CONFIGURED')),
                    'oanda (data)').status == ph.FAIL


def test_oanda_empty_response_warns():
    assert _by_name(ph.check_oanda(_probe(OANDA_STATUS='EMPTY')),
                    'oanda (data)').status == ph.WARN


def test_oanda_unprobed_is_unknown_never_ok():
    assert _by_name(ph.check_oanda(_probe(OANDA_STATUS='UNREACHABLE')),
                    'oanda (data)').status == ph.UNKNOWN
    assert _by_name(ph.check_oanda(_probe(OANDA_STATUS='')),
                    'oanda (data)').status == ph.UNKNOWN


def test_exec_and_data_are_reported_separately():
    """The whole point: one can be green while the other is red."""
    snap = _probe(OANDA_STATUS='FAIL', OANDA_ERROR='HTTP 503')
    oanda = _by_name(ph.check_oanda(snap), 'oanda (data)')
    assert oanda.status == ph.FAIL


# --- rendering -------------------------------------------------------------

def test_render_counts_failures_and_escapes_html():
    checks = [ph.Check('pass', ph.FAIL, 'error: a < b & c'),
              ph.Check('pod', ph.OK, 'Running 1/1')]
    out = ph.render(checks, NOW)
    assert '1 FAILED' in out
    assert '&lt;' in out and '&amp;' in out
    assert '<b>pass</b>' in out          # our own tags survive


def test_probe_error_is_reported_as_unknown_not_silence():
    checks = ph.unknown_checks('could not read the pod')
    assert all(c.status == ph.UNKNOWN for c in checks)
    assert 'could not read the pod' in ph.render(checks, NOW)


# ---------------------------------------------------------------------------
# ds81 docker source (production since 2026-12-01)
# ---------------------------------------------------------------------------

def _docker_fixture(tmp_path, monkeypatch, running=True):
    (tmp_path / 'last_pass.json').write_text(json.dumps(
        {'started': (NOW.isoformat()), 'finished': NOW.isoformat(), 'ok': True,
         'error': None}))
    (tmp_path / 'prop_guard_state_ctrader.json').write_text(json.dumps(
        {'last_updated': NOW.isoformat()}))
    envf = tmp_path / 'env'
    envf.write_text('VENUE=ctrader\nRUNNER_MODE=cron\nPROP_GUARD_HALT=1\n'
                    'PROP_GUARD_EVERY=1\nPROP_GUARD_VENUE=ctrader\n')
    monkeypatch.setattr(ph, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(ph, 'ENV_FILE', str(envf))
    state = ({'Running': True, 'Status': 'running', 'StartedAt': NOW.isoformat()}
             if running else
             {'Running': False, 'Status': 'exited', 'StartedAt': NOW.isoformat()})

    def fake(*args, timeout=90):
        if args[0] == 'inspect':
            return True, json.dumps([{'State': state, 'RestartCount': 0}]), ''
        if args[0] == 'exec' and 'glob' in ' '.join(args):
            # the probe's own cmdline contains the needle; the real code skips its
            # own pid, so a healthy container reports 1 here, never 2
            return True, '1\n', ''
        if args[0] == 'exec':
            return True, 'OANDA_STATUS=OK\nOANDA_LAST=2026-12-01T10:00:00Z\n', ''
        if args[0] == 'logs':
            return True, 'authenticated account=48171893 env=live\n', ''
        return False, '', 'nope'
    monkeypatch.setattr(ph, '_docker', fake)


def test_docker_source_healthy_container_passes(tmp_path, monkeypatch):
    _docker_fixture(tmp_path, monkeypatch, running=True)
    snap, err = ph.docker_snapshot()
    assert err is None
    checks = ph.collect_checks(snap, NOW, ph.probe_auth_docker)
    fails = [c for c in checks if c.status == ph.FAIL]
    assert not fails, fails


def test_docker_source_stopped_container_fails_loudly(tmp_path, monkeypatch):
    _docker_fixture(tmp_path, monkeypatch, running=False)
    snap, err = ph.docker_snapshot()
    assert err is None
    checks = ph.collect_checks(snap, NOW, ph.probe_auth_docker)
    statuses = {c.name: c.status for c in checks}
    assert statuses['pod'] == ph.FAIL, 'a stopped container must never read as up'
    assert statuses['runner'] == ph.FAIL


def test_docker_source_missing_container_is_unknown_not_silence(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(ph, '_docker',
                        lambda *a, timeout=90: (False, '', 'No such container: x'))
    snap, err = ph.docker_snapshot()
    assert snap is None
    assert 'no such container' in err


# --- FRED release calendar -------------------------------------------------
# A calendar that runs out is indistinguishable from a calendar that says "no
# event for 60 days": every news sleeve goes flat and looks disciplined. Six of
# the 38 deployed sleeves sat idle for months exactly this way (the image never
# carried the table), so the heartbeat must say so before the last date passes.

def _calendar_fixture(monkeypatch, horizon_days):
    last = (NOW.date() + __import__('datetime').timedelta(days=horizon_days)).isoformat()
    monkeypatch.setattr(ph, '_docker', lambda *a, timeout=30: (True, last + '\n', ''))


def test_calendar_healthy_horizon_is_ok(monkeypatch):
    _calendar_fixture(monkeypatch, 45)
    checks = ph.check_calendar(NOW)
    assert [c.status for c in checks] == [ph.OK], checks


def test_calendar_short_horizon_warns(monkeypatch):
    _calendar_fixture(monkeypatch, 5)
    checks = ph.check_calendar(NOW)
    assert [c.status for c in checks] == [ph.WARN], checks
    assert 'flat' in checks[0].detail


def test_calendar_expired_fails(monkeypatch):
    _calendar_fixture(monkeypatch, -3)
    checks = ph.check_calendar(NOW)
    assert [c.status for c in checks] == [ph.FAIL], checks


def test_calendar_missing_table_fails(monkeypatch):
    monkeypatch.setattr(ph, '_docker', lambda *a, timeout=30: (True, '', ''))
    checks = ph.check_calendar(NOW)
    assert [c.status for c in checks] == [ph.FAIL], checks
    assert 'fred_release_dates' in checks[0].detail


def test_calendar_unreadable_is_unknown_never_ok(monkeypatch):
    monkeypatch.setattr(ph, '_docker',
                        lambda *a, timeout=30: (False, '', 'container not running'))
    checks = ph.check_calendar(NOW)
    assert [c.status for c in checks] == [ph.UNKNOWN], checks


# --- order rejections ------------------------------------------------------

def test_order_rejects_clean_log_is_ok():
    c = ph.check_order_rejects('authenticated account=48171893 env=live\n')[0]
    assert c.status == ph.OK


def test_order_rejects_unreadable_log_is_unknown():
    assert ph.check_order_rejects(None)[0].status == ph.UNKNOWN
    assert ph.check_order_rejects('   \n')[0].status == ph.UNKNOWN


def test_order_rejects_trading_disabled_fails_immediately():
    log = (
        '  [ctrader] CN50_USD order REJECTED: TRADING_DISABLED Trading is disabled\n'
        '  [defer] cn50usd_auto_20261224_193030_i22 CN50_USD ENTRY FAILED — will retry\n'
    )
    c = ph.check_order_rejects(log)[0]
    assert c.status == ph.FAIL
    assert 'CN50_USD' in c.detail and 'TRADING_DISABLED' in c.detail

    retired = (
        log
        + 'reloaded 34 cTrader-tradeable sleeves; skipped 0:\n'
        + '  [defer] cn50usd_auto_20261224_193030_i22 no longer in the book — intent dropped\n'
    )
    assert ph.check_order_rejects(retired)[0].status == ph.OK


def test_order_rejects_transient_single_warns_and_drain_clears():
    one = '  [ctrader] DE30_EUR order REJECTED: MARKET_CLOSED Market is closed\n'
    assert ph.check_order_rejects(one)[0].status == ph.WARN

    recovered = (
        one
        + '  [defer] de30eur_auto_20261128_165228_i21 DE30_EUR ENTRY FAILED — will retry\n'
        + '  [defer] de30eur_auto_20261128_165228_i21 DE30_EUR DRAINED — OPEN BUY 1u\n'
    )
    assert ph.check_order_rejects(recovered)[0].status == ph.OK


def test_order_rejects_repeated_market_closed_fails():
    line = '  [ctrader] AU200_AUD order REJECTED: MARKET_CLOSED Market is closed\n'
    c = ph.check_order_rejects(line * 3)[0]
    assert c.status == ph.FAIL and 'x3' in c.detail


def test_order_rejects_close_and_bare_stop_fail():
    c1 = ph.check_order_rejects('  [ctrader] close 5780923 REJECTED: MARKET_CLOSED\n')[0]
    assert c1.status == ph.FAIL and '5780923' in c1.detail
    c2 = ph.check_order_rejects('  ⚠️ BROKER STOP FAILED (bad sl) — POSITION IS BARE\n')[0]
    assert c2.status == ph.FAIL and 'STOP/BARE' in c2.detail


# --- deferred queue --------------------------------------------------------

def test_deferred_empty_or_absent_is_ok():
    assert ph.check_deferred(_probe(), NOW)[0].status == ph.OK
    assert ph.check_deferred(_probe(DEFERRED_B64=_b64({})), NOW)[0].status == ph.OK


def test_deferred_waiting_young_is_ok():
    q = {'de30_i1': {'inst': 'DE30_EUR', 'kind': 'open', 'signal': 1,
                     'created': '2026-09-16T07:30:00+00:00'}}
    c = ph.check_deferred(_probe(DEFERRED_B64=_b64(q)), NOW, log='all quiet\n')[0]
    assert c.status == ph.OK and 'waiting for session open' in c.detail


def test_deferred_failing_in_log_fails():
    q = {'cn50usd_auto_20261224_193030_i22': {
        'inst': 'CN50_USD', 'kind': 'open', 'signal': -1,
        'created': '2026-09-16T01:16:00+00:00',
    }}
    log = '  [ctrader] CN50_USD order REJECTED: TRADING_DISABLED Trading is disabled\n'
    c = ph.check_deferred(_probe(DEFERRED_B64=_b64(q)), NOW, log=log)[0]
    assert c.status == ph.FAIL and 'TRADING_DISABLED' in c.detail


def test_deferred_stale_over_threshold_warns():
    q = {'de30_i1': {'inst': 'DE30_EUR', 'kind': 'open', 'signal': 1,
                     'created': '2026-09-15T20:00:00+00:00'}}
    c = ph.check_deferred(_probe(DEFERRED_B64=_b64(q)), NOW, log='all quiet\n')[0]
    assert c.status == ph.WARN and 'stuck' in c.detail


def test_deferred_corrupt_b64_is_unknown():
    c = ph.check_deferred(_probe(DEFERRED_B64='not-valid-b64!!'), NOW)[0]
    assert c.status == ph.UNKNOWN


# --- signal-vs-state parity ------------------------------------------------

def test_parity_all_matching_is_ok():
    probe = lambda: ({'checked': 36, 'halted': None,
                      'mismatches': [], 'deferred': [], 'errors': []}, None)
    c = ph.check_parity(_probe(), NOW, probe=probe)[0]
    assert c.status == ph.OK and '36/36' in c.detail


def test_parity_deferred_only_is_ok_and_named():
    probe = lambda: ({'checked': 36, 'halted': None,
                      'mismatches': [], 'deferred': ['cn50_i22'], 'errors': []}, None)
    c = ph.check_parity(_probe(), NOW, probe=probe)[0]
    assert c.status == ph.OK and '35/36' in c.detail and 'cn50_i22' in c.detail


def test_parity_mismatch_fails_loudly():
    probe = lambda: ({'checked': 36, 'halted': None,
                      'mismatches': [{'sid': 'cn50_i22', 'inst': 'CN50_USD',
                                      'calc': -1, 'state_sig': 0, 'side': 0, 'pos_id': None}],
                      'deferred': [], 'errors': []}, None)
    c = ph.check_parity(_probe(), NOW, probe=probe)[0]
    assert c.status == ph.FAIL and 'cn50_i22' in c.detail and 'want -1' in c.detail


def test_parity_halted_pauses_cleanly():
    probe = lambda: ({'checked': 0, 'halted': 'daily',
                      'mismatches': [], 'deferred': [], 'errors': []}, None)
    c = ph.check_parity(_probe(), NOW, probe=probe)[0]
    assert c.status == ph.OK and 'halt' in c.detail


def test_parity_probe_error_is_unknown():
    probe = lambda: (None, 'container not running')
    c = ph.check_parity(_probe(), NOW, probe=probe)[0]
    assert c.status == ph.UNKNOWN


def test_full_collect_checks_catches_cn50_trading_disabled(tmp_path, monkeypatch):
    _docker_fixture(tmp_path, monkeypatch, running=True)
    (tmp_path / 'deferred_actions.json').write_text(json.dumps({
        'cn50usd_auto_20261224_193030_i22': {
            'inst': 'CN50_USD', 'kind': 'open', 'signal': -1,
            'created': '2026-09-16T01:16:00+00:00',
        }
    }))
    snap, err = ph.docker_snapshot()
    assert err is None
    log = (
        'authenticated account=48171893 env=live\n'
        '  [ctrader] CN50_USD order REJECTED: TRADING_DISABLED Trading is disabled\n'
        '  [defer] cn50usd_auto_20261224_193030_i22 CN50_USD ENTRY FAILED — will retry\n'
    )
    parity = lambda: ({'checked': 36, 'halted': None,
                       'mismatches': [], 'deferred': ['cn50usd_auto_20261224_193030_i22'],
                       'errors': []}, None)
    checks = ph.collect_checks(snap, NOW, log_reader=lambda: log, parity_probe=parity)
    by = {c.name: c for c in checks}
    assert by['ctrader (exec)'].status == ph.OK
    assert by['orders'].status == ph.FAIL
    assert by['deferred'].status == ph.FAIL
    assert by['parity'].status == ph.OK
