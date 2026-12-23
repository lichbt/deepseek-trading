"""Hybrid validation: worker captures DB events; Mac replays them as sole writer."""
import concurrent.futures
import http.client
import json
import os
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


def test_importing_research_worker_does_not_mutate_env():
    """Importing research_worker in tests must not enable read-only mode process-wide."""
    assert os.environ.get('RESEARCH_WORKER_READONLY') != '1'


def test_captured_validation_collects_without_writing_and_uses_boot_hash(monkeypatch):
    def fake_validate(candidate, skip_insert=False):
        assert skip_insert is True
        V.record_validation(candidate['strategy_id'], {'n': 10}, 0.5, 0.0, 0.0,
                            'FAIL: test', torture_flags=[])
        return False, 'FAIL: test'

    monkeypatch.setattr(V, 'validate_strategy', fake_validate)
    # Even if on-disk files change after worker startup (validator_hash() changes),
    # validate_strategy_captured must keep reporting the boot-time hash of loaded code.
    monkeypatch.setattr(V, 'validator_hash', lambda: 'new_disk_hash_after_rsync')
    out = V.validate_strategy_captured({'strategy_id': 's1'})
    assert out['passed'] is False and out['message'] == 'FAIL: test'
    assert out['validator_hash'] == V._BOOT_VALIDATOR_HASH
    assert out['validator_hash'] != 'new_disk_hash_after_rsync'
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
    # Malformed signature: missing required positional args despite final_status kwarg
    ({'passed': True, 'message': 'PASS (D)', 'validator_hash': 'h1',
      'events': {'validation': [{'args': ['s_ok'],
                                  'kwargs': {'final_status': 'PASS (D)'}}],
                 'trials': []}}, 'h1'),
    # Unknown kwarg that would TypeError inside _db_record_validation
    ({'passed': True, 'message': 'PASS (D)', 'validator_hash': 'h1',
      'events': {'validation': [{'args': ['s_ok', {}, 1.0, 1.0, 1.0, 'PASS (D)'],
                                  'kwargs': {'bogus_kw': 1}}],
                 'trials': []}}, 'h1'),
    # Stale worker hash mismatch
    ({'passed': False, 'message': 'FAIL: x', 'validator_hash': 'stale_hash',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': []}}, 'fresh_hash'),
    # Older worker omitted validator_hash altogether (even when expected_hash=None)
    ({'passed': False, 'message': 'FAIL: x',
      'events': {'validation': [{'args': ['s_ok', {}, 0.0, 0.0, 0.0, 'FAIL: x'],
                                  'kwargs': {}}],
                 'trials': []}}, None),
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


def test_store_cached_dataframe_atomic_preserves_existing_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(DF, 'OANDA_CACHE_DIR', tmp_path)
    df1 = pd.DataFrame({'date': pd.to_datetime(['2020-01-01', '2020-01-02']),
                        'close': [1.1, 1.2]})
    replace_calls = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(DF.os, 'replace', spy_replace)
    DF._store_cached_dataframe(df1, 'EUR_USD', 'D', '2020-01-01', '2020-01-02')
    assert len(replace_calls) == 1
    assert replace_calls[0][0].name.endswith('.tmp')
    assert list(tmp_path.glob('*.tmp')) == []

    # Simulate a mid-write crash: existing cached file must stay intact and .tmp removed
    df2 = pd.DataFrame({'date': pd.to_datetime(['2020-01-03']), 'close': [9.9]})

    def failing_to_parquet(self, path, index=False):
        Path(path).write_bytes(b'partial-corrupt')
        raise OSError('disk full')

    monkeypatch.setattr(pd.DataFrame, 'to_parquet', failing_to_parquet)
    DF._store_cached_dataframe(df2, 'EUR_USD', 'D', '2020-01-01', '2020-01-02')
    assert list(tmp_path.glob('*.tmp')) == []
    loaded = DF._load_cached_dataframe('EUR_USD', 'D', '2020-01-01', '2020-01-02',
                                       immutable=True)
    assert loaded is not None and list(loaded['close']) == [1.1, 1.2]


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

    # Existing DB without table returns empty cleanly (OperationalError caught)
    con = sqlite3.connect(str(db_path))
    con.close()
    assert MF.get_fred_series('DGS10', '2020-01-01', '2020-01-10').empty

    # Existing DB with table is read in read-only mode
    con = sqlite3.connect(str(db_path))
    con.execute('CREATE TABLE fred_series (series_id TEXT, date TEXT, value REAL, fetched_at TEXT)')
    con.execute("INSERT INTO fred_series VALUES ('DGS10', '2020-01-02', 1.88, '2020-01-03')")
    con.commit()
    con.close()
    s = MF.get_fred_series('DGS10', '2020-01-01', '2020-01-10')
    assert len(s) == 1 and float(s.iloc[0]) == pytest.approx(1.88)


def test_worker_http_health_and_validation_errors(monkeypatch):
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
        assert body['validator_hash'] == V._BOOT_VALIDATOR_HASH

        conn.request('POST', '/validate', body='x' * 128,
                     headers={'Content-Type': 'application/json'})
        resp2 = conn.getresponse()
        resp2.read()
        assert resp2.status == 413

        conn.request('POST', '/validate', body='not-json',
                     headers={'Content-Type': 'application/json'})
        resp3 = conn.getresponse()
        resp3.read()
        assert resp3.status == 400

        conn.request('POST', '/validate', body='[]',
                     headers={'Content-Type': 'application/json'})
        resp4 = conn.getresponse()
        resp4.read()
        assert resp4.status == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_worker_subprocess_exec_one_isolates_and_returns_result():
    """Real --exec-one child subprocess validates a bad-code candidate and stamps hash."""
    cand = {
        'strategy_id': 'subproc_syntax_err_test',
        'instrument': 'EUR_USD',
        'timeframe': 'D',
        'rationale': 'syntax error subprocess isolation check',
        'code': 'def generate_signals(df, params):\n    return (((\n',
        'param_grid': {'n': [10]},
    }
    res = RW._run_validation_subprocess(cand, timeout=30)
    assert res['passed'] is False
    assert 'Code error' in res['message']
    assert res['validator_hash'] == V._BOOT_VALIDATOR_HASH
    V.verify_remote_payload(cand, res, expected_hash=V._BOOT_VALIDATOR_HASH)


def test_worker_subprocess_timeout_kills_process_group_and_returns_504(tmp_path, monkeypatch):
    """A hung child (>64KB payload, SIGTERM-ignoring + grandchild) is SIGKILLed and returns 504."""
    import subprocess as sp
    real_popen = sp.Popen
    spawned = []
    job_dirs = []
    gc_pid_file = tmp_path / 'grandchild.pid'

    def fake_popen(cmd, **kwargs):
        # Record job_dir from --result-file so we can assert temp-dir cleanup.
        res_idx = cmd.index('--result-file') + 1
        job_dirs.append(Path(cmd[res_idx]).parent)
        # Ignore SIGTERM and spawn a grandchild that also ignores SIGTERM.
        hang_cmd = [
            sys.executable, '-c',
            (
                'import signal, subprocess, sys, time; '
                'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                'gc = subprocess.Popen([sys.executable, "-c", '
                '"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]); '
                f'open({str(gc_pid_file)!r}, "w").write(str(gc.pid)); '
                'time.sleep(60)'
            ),
        ]
        p = real_popen(hang_cmd, **kwargs)
        spawned.append(p)
        return p

    monkeypatch.setattr(RW.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(RW, 'JOB_TIMEOUT', 1)
    monkeypatch.setattr(RW, 'TOKEN', '')
    monkeypatch.setattr(RW, 'MAX_BODY_BYTES', 1024 * 1024)
    monkeypatch.setattr(RW, '_SLOTS', threading.BoundedSemaphore(1))

    srv = ThreadingHTTPServer(('127.0.0.1', 0), RW.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        # >64KB candidate payload proves file-backed IPC never blocks on a 64KB pipe buffer
        body = json.dumps({
            'candidate': {'strategy_id': 'hang_test', 'pad': 'x' * 80_000}
        }).encode('utf-8')
        conn.request('POST', '/validate', body=body,
                     headers={'Content-Type': 'application/json'})
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode('utf-8'))
        assert resp.status == 504
        assert payload['timeout'] is True
        assert payload['validator_hash'] == PU.validator_hash()
        assert 'timeout' in payload['error'].lower()
        assert len(spawned) == 1
        assert spawned[0].poll() is not None
        assert len(job_dirs) == 1 and not job_dirs[0].exists()
        if gc_pid_file.exists():
            gc_pid = int(gc_pid_file.read_text().strip())
            with pytest.raises(ProcessLookupError):
                os.kill(gc_pid, 0)
        # Slot must be released immediately after timeout cleanup
        assert RW._SLOTS.acquire(blocking=False) is True
        RW._SLOTS.release()
    finally:
        conn.close()
        srv.shutdown()
        srv.server_close()


def test_remote_validate_call_records_worker_504_timeout_without_local_fallback(monkeypatch):
    """Worker HTTP 504 JSON timeout becomes a recorded CODE_TIMEOUT failure (no local retry);
    non-worker HTML 504 or hash-mismatched 504 still falls back locally (returns None)."""
    import io
    import urllib.error
    import meta_review as MR
    import reason_codes as RC
    import refine_codes as RFC

    vhash = 'test_vhash_504'
    researcher = AR.AutoResearcher.__new__(AR.AutoResearcher)

    def _http_err(code, body_bytes):
        return urllib.error.HTTPError(
            'http://127.0.0.1:20229/validate', code, 'Gateway Timeout',
            {}, io.BytesIO(body_bytes))

    # 1. Genuine worker 504 timeout -> valid fail payload, classified as CODE_TIMEOUT / INFRA / code
    worker_504 = json.dumps({
        'error': 'validation subprocess exceeded 540s timeout',
        'timeout': True,
        'validator_hash': vhash,
    }).encode('utf-8')
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(_http_err(504, worker_504)))
    cand = {'strategy_id': 's_hung_remote'}
    out = researcher._remote_validate_call(cand, expected_hash=vhash)
    assert out is not None and out['passed'] is False
    V.verify_remote_payload(cand, out, expected_hash=vhash)
    assert RC.classify('research_failed', out['message']) == RC.CODE_TIMEOUT
    assert RFC.classify('research_failed', out['message']) == RFC.INFRA
    assert MR._classify_gate(out['message']) == 'code'
    assert MR._classify_gate('FAIL: Strategy timed out during grid search (infinite loop)') == 'code'

    # 1b. Empty error string on 504 -> fall back locally (None)
    empty_err_504 = json.dumps({
        'error': '   ', 'timeout': True, 'validator_hash': vhash,
    }).encode('utf-8')
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(_http_err(504, empty_err_504)))
    assert researcher._remote_validate_call(cand, expected_hash=vhash) is None

    # 2. Hash mismatch on 504 -> fall back locally (None)
    stale_504 = json.dumps({
        'error': 'validation subprocess exceeded 540s timeout',
        'timeout': True,
        'validator_hash': 'different_hash',
    }).encode('utf-8')
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(_http_err(504, stale_504)))
    assert researcher._remote_validate_call(cand, expected_hash=vhash) is None

    # 3. Non-worker proxy HTML 504 -> fall back locally (None)
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(_http_err(504, b'<html>504</html>')))
    assert researcher._remote_validate_call(cand, expected_hash=vhash) is None

    # 4. Worker 500 error -> fall back locally (None)
    monkeypatch.setattr('urllib.request.urlopen',
                        lambda *a, **k: (_ for _ in ()).throw(_http_err(500, b'{"error":"boom"}')))
    assert researcher._remote_validate_call(cand, expected_hash=vhash) is None


def test_read_tail_bytes_truncates_large_log(tmp_path):
    p = tmp_path / 'big.log'
    p.write_bytes(b'A' * 100 + b'TAIL')
    out = RW._read_tail_bytes(str(p), limit=10)
    assert 'truncated 94 bytes' in out
    assert out.endswith('AAAAAATAIL')
