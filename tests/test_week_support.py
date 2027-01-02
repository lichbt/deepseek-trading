import json

import numpy as np
import pandas as pd

import fix_runner


def _row(sid, inst='EUR_JPY', tf='W', status='paper_trading'):
    return {
        'id': sid, 'status': status, 'timeframe': tf, 'instrument': inst,
        'code': 'def generate_signals(df, params):\n    return [0] * len(df)\n',
        'archetype': 'standard', 'instrument2': None,
        'best_params': json.dumps({'stop_mult': 1.5}),
    }


def test_load_sleeves_accepts_weekly_intraday_and_reports_unsupported(monkeypatch, tmp_path):
    state = {'n_strategies': 4, 'weights': {'w1': 0.25, 'h4': 0.25, 'h1': 0.25, 'm30': 0.25}}
    (tmp_path / 'portfolio_state.json').write_text(json.dumps(state))
    monkeypatch.setattr(fix_runner, '__file__', str(tmp_path / 'fix_runner.py'))
    monkeypatch.setattr(fix_runner.P, 'load_strategies', lambda: [
        _row('w1', tf='W'),
        _row('h4', tf='H4'),
        _row('h1', tf='H1'),
        _row('m30', tf='M30'),
    ])

    out, skipped = fix_runner.load_sleeves()

    assert [(s['sid'], s['tf']) for s in out] == [('w1', 'W'), ('h4', 'H4'), ('h1', 'H1')]
    assert skipped == [('m30', 'M30 timeframe not supported')]


def test_latest_uses_weekly_candles(monkeypatch):
    dates = pd.date_range('2025-01-03', periods=30, freq='W-FRI')
    close = np.linspace(100.0, 110.0, len(dates))
    fake = pd.DataFrame({
        'date': dates, 'open': close, 'high': close + 1.0,
        'low': close - 1.0, 'close': close,
    })
    calls = []

    def fake_fetch(inst, start, end, granularity='D'):
        calls.append((inst, start, end, granularity))
        return fake

    monkeypatch.setattr(fix_runner, 'get_candles_date_range', fake_fetch)
    sleeve = {
        'sid': 'w1', 'inst': 'EUR_JPY', 'tf': 'W', 'params': {}, 'arch': 'standard',
        'fn': lambda df, params: np.ones(len(df)),
    }

    sig, last_close, atr, kelly = fix_runner.latest(sleeve)

    assert len(calls) == 1 and calls[0][3] == 'W'
    assert calls[0][1] == '2015-01-01'
    assert sig == 1 and last_close == close[-1] and np.isfinite(atr)
