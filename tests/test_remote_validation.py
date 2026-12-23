"""Hybrid validation: worker captures DB events; Mac replays them as sole writer."""
import concurrent.futures
import http.client
import json
import sqlite3
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import auto_research as AR
import data_fetcher as DF
import macro_fetcher as MF
import pipeline_utils as PU
import validator as V
from scripts import research_worker as RW


def test_captured_validation_collects_without_writing(monkeypatch):
    def fake_validate(candidate, skip_insert=False):
        assert skip_insert is True
        V.record_validation(candidate['strategy_id'], {'n': 10}, 0.5, 0.0, 0.0,
                            'FAIL: test', torture_flags=[])
        return False, 'FAIL: test'

    monkeypatch.setattr(V, 'validate_strategy', fake_validate)
    out = V.validate_strategy_captured({'strategy_id': 's1'})
    assert out['passed'] is False and out['message'] == 'FAIL: test'
    assert out['validator_hash'] == PU.validator_hash()
    assert len(out['events']['validation']) == 1
    assert out['events']['validation'][0]['args'][0] == 's1'
    assert V._get_capture() is None


def test_captured_validation_concurrent_threads_are_isolated(monkeypatch):
    """Two threads inside validate_strategy_captured concurrently must never
    cross-contaminate captured validation/trial events or leak capture state."""
    entered = threading.Barrier(2, timeout=5)
    recorded = threading.Barrier(2, timeout=5)

    def fake_validate(candidate, skip_insert=False):
        sid = candidate['strategy_id']
        entered.wait()
        V.record_validation(sid, {'k': sid}, 0.8, 0.7, 0.6, f'PASS ({sid})',
                            torture_flags=[])
        cap = V._get_capture()
        assert cap is not None
        cap['trials'].append({'strategy_id': sid, 'sharpe': 1.2})
        recorded.wait()
        return True, f'PASS ({sid})'

    monkeypatch.setattr(V, 'validate_strategy', fake_validate)
    results = {}
    errors = []

    def run_one(sid):
        try:
            results[sid] = V.validate_strategy_captured({'strategy_id': sid})
            assert V._get_capture() is None
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run_one, args=('cand_A',))
    t2 = threading.Thread(target=run_one, args=('cand_B',))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert errors == []
    for sid in ('cand_A', 'cand_B'):
        res = results[sid]
        assert res['passed'] is True
        assert [ev['args'][0] for ev in res['events']['validation']] == [sid]
        assert [tr['strategy_id'] for tr in res['events']['trials']] == [sid]
    assert V._get_capture() is None


def test_apply_remote_result_prepares_then_replays(monkeypatch):
    seq = []
    monkeypatch.setattr(V, 'prepare_candidate', lambda c: (seq.append('prepare') or (True, 'OK')))
    monkeypatch.setattr(V, '_db_record_validation',
                        lambda *a, **k: seq.append(('record', a[0], k)))
    out = V.apply_remote_result(
        {'strategy_id': 's2'},
        {'passed': True, 'message': 'PASS (D)',
         'validator_hash': PU.validator_hash(),
         'events': {'validation': [{'args': ['s2', {}, 1.0, 1.0, 1.0, 'PASS (D)'],
                                     'kwargs': {'torture_flags': []}}],
                    'trials': []}},
        expected_hash=PU.validator_hash())
    assert out == (True, 'PASS (D)')
    assert seq[0] == 'prepare'
    assert seq[1][0] == 'record' and seq[1][1] == 's2'

    # Failure message containing the substring 'pass' must still verify as passed=False
    out_fail = V.apply_remote_result(
        {'strategy_id': 's2_fail'},
        {'passed': False, 'message': "FAIL: Code error: name 'pass_ok' not defined",
         'validator_hash': PU.validator_hash(),
         'events': {'validation': [
             {'args': ['s2_fail', {}, 0.0, 0.0, 0.0,
                       "fail: FAIL: Code error: name 'pass_ok' not defined"],
              'kwargs': {}}],
                    'trials': []}},
        expected_hash=PU.validator_hash())
    assert out_fail[0] is False


def test_apply_remote_result_duplicate_does_not_replay(monkeypatch):
    called = []
    monkeypatch.setattr(V, 'prepare_candidate', lambda c: (False, 'FAIL: Duplicate fingerprint'))
    monkeypatch.setattr(V, '_db_record_validation', lambda *a, **k: called.append(1))
    out = V.apply_remote_result(
        {'strategy_id': 's3'},
        {'passed': True, 'message': 'PASS (D)',
         'validator_hash': PU.validator_hash(),
         'events': {'validation': [{'args': ['s3', {}, 1.0, 1.0, 1.0, 'PASS (D)'],
                                     'kwargs': {}}],
                    'trials': []}})
    assert out[0] is False and 'Duplicate' in out[1]
    assert called == []


@pytest.mark.parametrize('bad_payload,expected_hash', [
    # Empty validation events (thread B saw _CAPTURE=None)
    ({'passed': False, 'message': 'FAIL: x', 'validator_hash': 'h1',
      'events': {'validation': [], 'trials': []}}, 'h1'),
    # Cross-contaminated validation event (wrong strategy_id)
    ({'passed': False, 'message': 'FAIL: x', 'validator_hash': 'h1',
      'events': {'validation': [{'args': ['OTHER_SID', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': []}}, 'h1'),
    # Cross-contaminated trial event
    ({'passed': False, 'message': 'FAIL: x', 'validator_hash': 'h1',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': [{'strategy_id': 'OTHER_SID', 'sharpe': 0.1}]}}, 'h1'),
    # passed flag disagrees with captured final_status
    ({'passed': True, 'message': 'PASS (D)', 'validator_hash': 'h1',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: IS 0.0 < 0.3'],
                                  'kwargs': {}}],
                 'trials': []}}, 'h1'),
    # Stale worker hash mismatch
    ({'passed': False, 'message': 'FAIL: x', 'validator_hash': 'stale_hash',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': []}}, 'fresh_hash'),
    # Older worker omitted validator_hash altogether
    ({'passed': False, 'message': 'FAIL: x',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': []}}, 'fresh_hash'),
])
def test_apply_remote_result_rejects_bad_payload_before_insert(
        monkeypatch, bad_payload, expected_hash):
    prepare_called = []
    record_called = []
    monkeypatch.setattr(V, 'prepare_candidate', lambda c: prepare_called.append(c))
    monkeypatch.setattr(V, '_db_record_validation', lambda *a, **k: record_called.append(1))
    with pytest.raises(V.RemotePayloadError):
        V.apply_remote_result({'strategy_id': 's_ok'}, bad_payload,
                              expected_hash=expected_hash)
    assert prepare_called == []
    assert record_called == []


def test_drain_remote_pending_non_fifo_and_local_fallback(monkeypatch):
    """wait=False drains completed later futures without waiting on slow head;
    RemotePayloadError triggers clean local validation fallback."""
    f_slow = concurrent.futures.Future()
    f_fast = concurrent.futures.Future()
    f_bad = concurrent.futures.Future()

    vhash = 'test_vhash'
    f_fast.set_result({
        'passed': True, 'message': 'PASS (D)', 'validator_hash': vhash,
        'events': {'validation': [{'args': ['s_fast', {}, 1.0, 1.0, 1.0, 'PASS (D)'],
                                    'kwargs': {}}], 'trials': []},
    })
    # Cross-contaminated payload on f_bad must fall back locally
    f_bad.set_result({
        'passed': False, 'message': 'FAIL: x', 'validator_hash': vhash,
        'events': {'validation': [{'args': ['WRONG', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                    'kwargs': {}}], 'trials': []},
    })

    monkeypatch.setattr(V, 'prepare_candidate', lambda c: (True, 'OK'))
    monkeypatch.setattr(V, '_db_record_validation', lambda *a, **k: None)

    local_calls = []
    finished = []

    def validate_local(cand):
        local_calls.append(cand['strategy_id'])
        return False, f"FAIL: local({cand['strategy_id']})"

    def finish_fn(cand, passed, msg, results):
        finished.append((cand['strategy_id'], passed, msg))

    pending = [
        (f_slow, {'strategy_id': 's_slow'}),
        (f_fast, {'strategy_id': 's_fast'}),
        (f_bad, {'strategy_id': 's_bad'}),
    ]

    # Non-blocking drain must process s_fast and s_bad even though s_slow is not done
    AR._drain_remote_pending(pending, validate_local, finish_fn, {},
                             wait=False, expected_hash=vhash)
    assert [c['strategy_id'] for _, c in pending] == ['s_slow']
    assert ('s_fast', True, 'PASS (D)') in finished
    assert ('s_bad', False, 'FAIL: local(s_bad)') in finished
    assert local_calls == ['s_bad']

    # Complete s_slow and drain with wait=True
    f_slow.set_result({
        'passed': False, 'message': 'FAIL: slow', 'validator_hash': vhash,
        'events': {'validation': [{'args': ['s_slow', {}, 0.1, 0.0, 0.0, 'FAIL: slow'],
                                    'kwargs': {}}], 'trials': []},
    })
    AR._drain_remote_pending(pending, validate_local, finish_fn, {},
                             wait=True, expected_hash=vhash)
    assert pending == []
    assert ('s_slow', False, 'FAIL: slow') in finished


def test_store_cached_dataframe_atomic(tmp_path, monkeypatch):
    monkeypatch.setattr(DF, 'OANDA_CACHE_DIR', tmp_path)
    df = pd.DataFrame({'date': pd.to_datetime(['2020-01-01', '2020-01-02']),
                       'close': [1.1, 1.2]})
    DF._store_cached_dataframe(df, 'EUR_USD', 'D', '2020-01-01', '2020-01-02')
    loaded = DF._load_cached_dataframe('EUR_USD', 'D', '2020-01-01', '2020-01-02',
                                       immutable=True)
    assert loaded is not None and len(loaded) == 2
    assert list(tmp_path.glob('*.tmp')) == []


def test_macro_fetcher_readonly_skips_writes(tmp_path, monkeypatch):
    db_path = tmp_path / 'macro_data.db'
    monkeypatch.setattr(MF, 'MACRO_DB', db_path)
    monkeypatch.setattr(MF, 'FRED_API_KEY', 'dummy-key')
    monkeypatch.setenv('RESEARCH_WORKER_READONLY', '1')
    monkeypatch.setattr(MF, '_init_macro_db',
                        lambda: (_ for _ in ()).throw(AssertionError('DDL forbidden')))
    monkeypatch.setattr(MF, '_fetch_fred_api',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('API forbidden')))

    # Missing DB returns empty without creating file
    s_empty = MF.get_fred_series('DGS10', '2020-01-01', '2020-01-10')
    assert s_empty.empty
    assert not db_path.exists()

    # Existing DB is read in read-only mode
    con = sqlite3.connect(str(db_path))
    con.execute('CREATE TABLE fred_series (series_id TEXT, date TEXT, value REAL, fetched_at TEXT)')
    con.execute("INSERT INTO fred_series VALUES ('DGS10', '2020-01-02', 1.88, '2020-01-03')")
    con.commit()
    con.close()
    s = MF.get_fred_series('DGS10', '2020-01-01', '2020-01-10')
    assert len(s) == 1 and float(s.iloc[0]) == pytest.approx(1.88)


def test_worker_http_health_and_payload_limit(monkeypatch):
    monkeypatch.setattr(RW, 'TOKEN', '')
    monkeypatch.setattr(RW, 'MAX_BODY_BYTES', 64)
    srv = ThreadingHTTPServer(('127.0.0.1', 0), RW.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        conn.request('GET', '/health')
        resp = conn.getresponse()
        body = json.loads(resp.read().decode('utf-8'))
        assert resp.status == 200
        assert body['ok'] is True
        assert body['validator_hash'] == PU.validator_hash()

        conn.request('POST', '/validate', body='x' * 128,
                     headers={'Content-Type': 'application/json'})
        resp2 = conn.getresponse()
        resp2.read()
        assert resp2.status == 413
    finally:
        srv.shutdown()
        srv.server_close()
