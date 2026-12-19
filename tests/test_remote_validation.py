"""Hybrid validation: worker captures DB events; Mac replays them as sole writer."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import validator as V


def test_captured_validation_collects_without_writing(monkeypatch):
    def fake_validate(candidate, skip_insert=False):
        assert skip_insert is True
        V.record_validation(candidate['strategy_id'], {'n': 10}, 0.5, 0.0, 0.0,
                            'FAIL: test', torture_flags=[])
        return False, 'FAIL: test'

    monkeypatch.setattr(V, 'validate_strategy', fake_validate)
    out = V.validate_strategy_captured({'strategy_id': 's1'})
    assert out['passed'] is False and out['message'] == 'FAIL: test'
    assert len(out['events']['validation']) == 1
    assert out['events']['validation'][0]['args'][0] == 's1'
    assert V._CAPTURE is None


def test_apply_remote_result_prepares_then_replays(monkeypatch):
    seq = []
    monkeypatch.setattr(V, 'prepare_candidate', lambda c: (seq.append('prepare') or (True, 'OK')))
    monkeypatch.setattr(V, '_db_record_validation',
                        lambda *a, **k: seq.append(('record', a[0], k)))
    out = V.apply_remote_result(
        {'strategy_id': 's2'},
        {'passed': True, 'message': 'PASS (D)',
         'events': {'validation': [{'args': ['s2', {}, 1.0, 1.0, 1.0, 'PASS (D)'],
                                     'kwargs': {'torture_flags': []}}],
                    'trials': []}})
    assert out == (True, 'PASS (D)')
    assert seq[0] == 'prepare'
    assert seq[1][0] == 'record' and seq[1][1] == 's2'


def test_apply_remote_result_duplicate_does_not_replay(monkeypatch):
    called = []
    monkeypatch.setattr(V, 'prepare_candidate', lambda c: (False, 'FAIL: Duplicate fingerprint'))
    monkeypatch.setattr(V, '_db_record_validation', lambda *a, **k: called.append(1))
    out = V.apply_remote_result(
        {'strategy_id': 's3'},
        {'passed': True, 'message': 'PASS (D)',
         'events': {'validation': [{'args': ['s3'], 'kwargs': {}}], 'trials': []}})
    assert out[0] is False and 'Duplicate' in out[1]
    assert called == []
