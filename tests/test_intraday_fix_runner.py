"""Tests for H4 and H1 execution on ds81 (fix_runner).

Covers:
  1. latest() fetching exact UTC ISO bounds and single-chunk lookbacks for H4/H1.
  2. intraday_bar_slot() / intraday_due_timeframes() across winter & summer NY DST.
  3. run_once(..., timeframes=...) scoping: evaluates only matching TFs while
     preserving full-book orphan detection, open-risk caps, and peer correlation.
  4. Intraday interaction with DEFER_SHUT_MARKET and ROLL_FLAT_REOPEN.
  5. _run_triggered() handling of INTRADAY_TRIGGER_FILE (crash-safe consume,
     receipt persistence, retry on failure, no-op when no intraday TF is due).
"""
import importlib
import json
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import fix_runner as fr


class _Break(Exception):
    pass


def _break_sleep(_secs):
    raise _Break()


class _FakeAdapter:
    symbol = 'EURUSD'

    def __init__(self, open_ids=None, shut=False):
        self._open_ids = dict(open_ids or {})
        self.shut = shut
        self.orders = []
        self.closes = []
        self.stops = []
        self.fix = type('_Sess', (), {'rate': {}, 'quotes': {}, 'positions': {}})()

    def open_pos_ids(self):
        return dict(self._open_ids)

    def execute_order(self, signed_units, tag, stop_loss=None):
        self.orders.append((signed_units, tag, stop_loss))
        pid = f'POS_{len(self.orders)}'
        self._open_ids[pid] = signed_units
        return pid

    def place_stop(self, pos_id, units, side, px):
        self.stops.append((pos_id, units, side, px))
        return {'ord_status': '0', 'ref': str(pos_id)}

    def cancel_stop(self, ref, side):
        return {'ord_status': '4'}

    def close_position(self, pos_id, units, side):
        self.closes.append((pos_id, units, side))
        self._open_ids.pop(pos_id, None)
        return {'ord_status': '2'}


class _FakePrice:
    def __init__(self, px=1.10):
        self.px = px

    def get_current_price(self):
        return self.px


# ── 1. latest() for H4 and H1 ────────────────────────────────────────────────

@pytest.mark.parametrize('tf,expected_days', [('H4', 179), ('H1', 89)])
def test_latest_intraday_uses_exact_utc_timestamp_and_bounded_lookback(
    monkeypatch, tf, expected_days,
):
    now = datetime(2027, 1, 2, 14, 2, 0, tzinfo=timezone.utc)
    dates = pd.date_range('2026-12-20', periods=30, freq='h')
    close = np.linspace(100.0, 105.0, len(dates))
    fake = pd.DataFrame({
        'date': dates, 'open': close, 'high': close + 1.0,
        'low': close - 1.0, 'close': close,
    })
    calls = []

    def fake_fetch(inst, start, end, granularity='D'):
        calls.append((inst, start, end, granularity))
        return fake

    monkeypatch.setattr(fr, 'get_candles_date_range', fake_fetch)
    sleeve = {
        'sid': f's_{tf.lower()}', 'inst': 'EUR_USD', 'tf': tf,
        'params': {}, 'arch': 'standard', 'instrument2': None,
        'fn': lambda df, params: np.ones(len(df)),
    }

    sig, last_close, atr, kelly = fr.latest(sleeve, now=now)

    assert len(calls) == 1
    inst, start, end, gran = calls[0]
    assert inst == 'EUR_USD' and gran == tf
    assert end == '2027-01-02T14:02:00Z'
    assert (now.date() - datetime.strptime(start, '%Y-%m-%d').date()).days == expected_days
    assert sig == 1 and last_close == close[-1] and np.isfinite(atr)


# ── 2. Broker-clock H4/H1 bar slots across DST ───────────────────────────────

def test_intraday_h4_slot_follows_ny_dst_boundaries():
    # Winter (EST = UTC-5 -> broker = UTC+2): H4 closes at 22/02/06/10/14/18Z.
    s_01 = fr.intraday_bar_slot('H4', datetime(2027, 1, 2, 1, 2, tzinfo=timezone.utc))
    s_02 = fr.intraday_bar_slot('H4', datetime(2027, 1, 2, 2, 2, tzinfo=timezone.utc))
    s_03 = fr.intraday_bar_slot('H4', datetime(2027, 1, 2, 3, 2, tzinfo=timezone.utc))
    s_05 = fr.intraday_bar_slot('H4', datetime(2027, 1, 2, 5, 2, tzinfo=timezone.utc))
    s_06 = fr.intraday_bar_slot('H4', datetime(2027, 1, 2, 6, 2, tzinfo=timezone.utc))
    assert s_01 != s_02
    assert s_02 == s_03 == s_05
    assert s_05 != s_06

    # Summer (EDT = UTC-4 -> broker = UTC+3): H4 closes at 21/01/05/09/13/17Z.
    u_00 = fr.intraday_bar_slot('H4', datetime(2026, 7, 2, 0, 2, tzinfo=timezone.utc))
    u_01 = fr.intraday_bar_slot('H4', datetime(2026, 7, 2, 1, 2, tzinfo=timezone.utc))
    u_04 = fr.intraday_bar_slot('H4', datetime(2026, 7, 2, 4, 2, tzinfo=timezone.utc))
    u_05 = fr.intraday_bar_slot('H4', datetime(2026, 7, 2, 5, 2, tzinfo=timezone.utc))
    assert u_00 != u_01
    assert u_01 == u_04
    assert u_04 != u_05


def test_intraday_due_timeframes_respects_book_and_slots():
    now_02 = datetime(2027, 1, 2, 2, 2, tzinfo=timezone.utc)
    now_03 = datetime(2027, 1, 2, 3, 2, tzinfo=timezone.utc)
    now_06 = datetime(2027, 1, 2, 6, 2, tzinfo=timezone.utc)

    daily_only = [{'sid': 'd1', 'tf': 'D'}, {'sid': 'w1', 'tf': 'W'}]
    assert fr.intraday_due_timeframes(daily_only, now_02, {}) == set()

    h4_only = [{'sid': 'd1', 'tf': 'D'}, {'sid': 'h4_1', 'tf': 'H4'}]
    assert fr.intraday_due_timeframes(h4_only, now_02, {}) == {'H4'}
    slots = {'H4': fr.intraday_bar_slot('H4', now_02)}
    assert fr.intraday_due_timeframes(h4_only, now_03, slots) == set()
    assert fr.intraday_due_timeframes(h4_only, now_06, slots) == {'H4'}

    mixed = [{'sid': 'd1', 'tf': 'D'}, {'sid': 'h4_1', 'tf': 'H4'}, {'sid': 'h1_1', 'tf': 'H1'}]
    assert fr.intraday_due_timeframes(mixed, now_02, {}) == {'H1', 'H4'}
    assert fr.intraday_due_timeframes(mixed, now_03, slots) == {'H1'}
    assert fr.intraday_due_timeframes(mixed, now_06, slots) == {'H1', 'H4'}


# ── 3. run_once(..., timeframes=...) isolation & full-book safety ──────────────

def test_run_once_intraday_only_evaluates_intraday_and_never_orphans_daily(
    monkeypatch, tmp_path,
):
    """Critical safety invariant: an intraday pass must NEVER treat daily/weekly
    open positions as orphans and must NOT fetch candles for daily sleeves."""
    monkeypatch.setattr(fr, 'VENUE', 'ctrader')
    monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(fr, 'DEFER_SHUT_MARKET', False)
    monkeypatch.setattr(fr, 'GUARD_ENABLED', False)
    monkeypatch.setattr(fr, 'market_shut', lambda *a, **k: False)
    monkeypatch.setattr(fr, 'q2usd', lambda inst: 1.0)
    monkeypatch.setattr(fr, 'size_units', lambda *a, **k: (1000.0, (1000.0, 1000.0)))
    monkeypatch.setattr(fr, 'min_lot_implied_risk', lambda *a, **k: (1000.0, (1000.0, 1000.0), 0.005))

    sleeves = [
        {'sid': 'daily_1', 'inst': 'EUR_USD', 'tf': 'D', 'params': {'stop_mult': 2.0},
         'ws': 1.0, 'decay_kelly_scale': 1.0, 'corr_peers': [], 'fn': lambda d, p: [1]},
        {'sid': 'h1_1', 'inst': 'EUR_USD', 'tf': 'H1', 'params': {'stop_mult': 2.0},
         'ws': 1.0, 'decay_kelly_scale': 1.0, 'corr_peers': ['daily_1'], 'fn': lambda d, p: [1]},
    ]
    state = {
        'daily_1': {'signal': 1, 'pos_id': 'P_DAILY', 'units': 1000.0, 'side': 1,
                    'stop': 1.05, 'stop_ref': {'ord_status': '0', 'ref': 'P_DAILY'},
                    'inst': 'EUR_USD', 'entry': 1.10, 'risk_usd': 500.0},
    }
    evaluated = []
    monkeypatch.setattr(fr, 'latest', lambda s: (evaluated.append(s['sid']) or 1, 1.10, 0.01, 1.0))

    ad = _FakeAdapter(open_ids={'P_DAILY': 1000.0})
    adapters = {'fix': {'EUR_USD': ad}, 'price': {'EUR_USD': _FakePrice(1.10)}, 'equity': lambda: 100000.0}

    fr.run_once(sleeves, state, live=True, adapters=adapters, trade=True, timeframes={'H1'})

    assert evaluated == ['h1_1'], 'daily sleeve must not be evaluated on an H1 pass'
    assert ad.closes == [], 'daily position must NEVER be closed as an orphan'
    assert state['daily_1']['pos_id'] == 'P_DAILY'
    assert state['h1_1']['pos_id'] == 'POS_1'
    assert len(ad.orders) == 1


def test_run_once_clears_stale_deferred_intent_when_intraday_signal_reverts(
    monkeypatch, tmp_path,
):
    """If an H1 sleeve deferred a BUY while shut, and the next H1 bar reverts
    to 0 (matching FLAT(0)), the stale BUY intent must be cleared."""
    monkeypatch.setattr(fr, 'VENUE', 'ctrader')
    monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(fr, 'DEFER_FILE', str(tmp_path / 'deferred.json'))
    monkeypatch.setattr(fr, 'DEFER_SHUT_MARKET', True)
    monkeypatch.setattr(fr, 'GUARD_ENABLED', False)
    monkeypatch.setattr(fr, 'min_lot_implied_risk', lambda *a, **k: (1000.0, (1000.0, 1000.0), 0.005))

    now = datetime(2027, 1, 2, 0, 2, tzinfo=timezone.utc)
    fr.defer_action('h1_1', 'AU200_AUD', 'open', 1, 0, 2.0, 1.5, 50.0, {}, now, '2027-01-02')
    assert 'h1_1' in fr._read_deferred()

    sleeves = [
        {'sid': 'h1_1', 'inst': 'AU200_AUD', 'tf': 'H1', 'params': {'stop_mult': 1.5},
         'ws': 1.0, 'decay_kelly_scale': 1.0, 'fn': lambda d, p: [0]},
    ]
    state = {'h1_1': fr.FLAT(0)}
    monkeypatch.setattr(fr, 'latest', lambda s: (0, 8000.0, 50.0, 1.0))

    ad = _FakeAdapter()
    adapters = {'fix': {'AU200_AUD': ad}, 'price': {'AU200_AUD': _FakePrice(8000.0)}, 'equity': lambda: 100000.0}
    fr.run_once(sleeves, state, live=True, adapters=adapters, trade=True, timeframes={'H1'})

    assert 'h1_1' not in fr._read_deferred()


def test_run_once_does_not_defer_over_active_roll_flat_reopen(monkeypatch, tmp_path):
    """During the post-roll shut window, a sleeve with a fresh roll-flat carry
    must NOT be queued into deferred_actions when ROLL_FLAT_REOPEN is armed."""
    monkeypatch.setattr(fr, 'VENUE', 'ctrader')
    monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(fr, 'DEFER_FILE', str(tmp_path / 'deferred.json'))
    monkeypatch.setattr(fr, 'DEFER_SHUT_MARKET', True)
    monkeypatch.setattr(fr, 'ROLL_FLAT', True)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN', True)
    monkeypatch.setattr(fr, 'GUARD_ENABLED', False)
    monkeypatch.setattr(fr, 'market_shut', lambda *a, **k: True)
    monkeypatch.setattr(fr, '_carry_is_fresh', lambda day, now=None: True)
    monkeypatch.setattr(fr, 'size_units', lambda *a, **k: (1.0, (0.01, 0.01)))
    monkeypatch.setattr(fr, 'min_lot_implied_risk', lambda *a, **k: (0.01, (0.01, 0.01), 0.001))

    sleeves = [
        {'sid': 'h4_nas', 'inst': 'NAS100_USD', 'tf': 'H4', 'params': {'stop_mult': 2.0},
         'ws': 1.0, 'decay_kelly_scale': 1.0, 'fn': lambda d, p: [1]},
    ]
    st = fr.FLAT(0)
    st.update({'carry_stop': 21000.0, 'carry_units': 1.0, 'carry_side': 1,
               'carry_entry': 21200.0, 'carry_day': '2027-01-01'})
    state = {'h4_nas': st}
    monkeypatch.setattr(fr, 'latest', lambda s: (1, 21300.0, 100.0, 1.0))

    ad = _FakeAdapter()
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _FakePrice(21300.0)}, 'equity': lambda: 100000.0}
    fr.run_once(sleeves, state, live=True, adapters=adapters, trade=True, timeframes={'H4'})

    assert fr._read_deferred() == {}
    assert state['h4_nas']['carry_stop'] == 21000.0


# ── 4. _run_triggered() with INTRADAY_TRIGGER_FILE ───────────────────────────

@pytest.fixture
def cron_runner(monkeypatch, tmp_path):
    monkeypatch.setenv('RUNNER_MODE', 'cron')
    monkeypatch.setenv('TRIGGER_POLL', '0')
    monkeypatch.setenv('PROP_GUARD_HALT', '0')
    monkeypatch.setenv('ROLL_FLAT', '0')
    monkeypatch.setenv('WEEKEND_FLAT', '0')
    monkeypatch.setenv('DEFER_SHUT_MARKET', '0')
    import fix_runner
    importlib.reload(fix_runner)
    monkeypatch.setattr(fix_runner, 'TRIGGER_FILE', str(tmp_path / 'trade_now'))
    monkeypatch.setattr(fix_runner, 'RECEIPT_FILE', str(tmp_path / 'last_pass.json'))
    monkeypatch.setattr(fix_runner, 'INTRADAY_TRIGGER_FILE', str(tmp_path / 'trade_intraday_now'))
    monkeypatch.setattr(fix_runner, 'INTRADAY_RECEIPT_FILE', str(tmp_path / 'last_intraday_pass.json'))
    monkeypatch.setattr(fix_runner, 'EQUITY_TRIGGER', str(tmp_path / 'equity_now'))
    monkeypatch.setattr(fix_runner, 'refresh_equity_page', lambda: None)
    yield fix_runner
    importlib.reload(fix_runner)


def test_intraday_trigger_runs_due_tfs_and_writes_separate_receipt(cron_runner, monkeypatch):
    open(cron_runner.INTRADAY_TRIGGER_FILE, 'w').close()
    calls = []
    monkeypatch.setattr(
        cron_runner, 'run_once',
        lambda sleeves, state, live, adapters, trade=True, timeframes=None:
            calls.append((trade, sorted(timeframes or []))),
    )
    monkeypatch.setattr(cron_runner.time, 'sleep', _break_sleep)

    sleeves = [{'sid': 'd1', 'tf': 'D'}, {'sid': 'h4_1', 'tf': 'H4'}, {'sid': 'h1_1', 'tf': 'H1'}]
    with pytest.raises(_Break):
        cron_runner._run_triggered(sleeves, {}, True, None)

    assert calls == [(True, ['H1', 'H4'])]
    assert not os.path.exists(cron_runner.INTRADAY_TRIGGER_FILE)
    assert not os.path.exists(cron_runner.RECEIPT_FILE), 'daily receipt must stay untouched'
    receipt = json.load(open(cron_runner.INTRADAY_RECEIPT_FILE))
    assert receipt['ok'] is True
    assert receipt['timeframes'] == ['H1', 'H4']
    assert 'H4' in receipt['slots'] and 'H1' in receipt['slots']


def test_intraday_trigger_failure_does_not_advance_h4_slot(cron_runner, monkeypatch):
    open(cron_runner.INTRADAY_TRIGGER_FILE, 'w').close()
    monkeypatch.setattr(
        cron_runner, 'run_once',
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('oanda timeout')),
    )
    monkeypatch.setattr(cron_runner.time, 'sleep', _break_sleep)

    sleeves = [{'sid': 'h4_1', 'tf': 'H4'}]
    with pytest.raises(_Break):
        cron_runner._run_triggered(sleeves, {}, True, None)

    assert not os.path.exists(cron_runner.INTRADAY_TRIGGER_FILE)
    receipt = json.load(open(cron_runner.INTRADAY_RECEIPT_FILE))
    assert receipt['ok'] is False
    assert 'oanda timeout' in receipt['error']
    assert 'H4' not in receipt['slots'], 'failed H4 pass must retry next hour'


def test_intraday_trigger_is_noop_when_only_daily_sleeves_loaded(cron_runner, monkeypatch):
    open(cron_runner.INTRADAY_TRIGGER_FILE, 'w').close()
    calls = []
    monkeypatch.setattr(cron_runner, 'run_once', lambda *a, **k: calls.append(1))
    monkeypatch.setattr(cron_runner.time, 'sleep', _break_sleep)

    with pytest.raises(_Break):
        cron_runner._run_triggered([{'sid': 'd1', 'tf': 'D'}], {}, True, None)

    assert calls == []
    assert not os.path.exists(cron_runner.INTRADAY_TRIGGER_FILE)
    receipt = json.load(open(cron_runner.INTRADAY_RECEIPT_FILE))
    assert receipt['ok'] is True and receipt['timeframes'] == []
