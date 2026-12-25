"""Post-roll reopen (`roll_flat_reopen`) and multi-market open-hour handling.

Verifies:
  1. Default ROLL_FLAT_LEAD is 25m (15m before index close, 12m active window).
  2. `session_start` mirrors `session_end` across America/New_York and Europe/Bucharest.
  3. `latest(s, now=...)` uses the broker day so 23:05Z fetches today's just-closed bar.
  4. Multi-market staggered reopen: NAS100 resumes at 23:05Z (5m after NY reopen)
     while HK33 stays pending in the same latch until 02:20Z (5m after HK open).
  5. Signal flip/exit on the newly closed bar cancels reopen (zero wasted RT).
  6. Stop-out while flat preserves signal (`FLAT(sig)`) and stays flat.
  7. Guard halt (and corrupt halt) fail closed and block reopen.
  8. Broker reject / holiday backs off without losing carry and retries cleanly.
  9. Subsequent 01:15Z `run_once` sees the resumed position and never double-opens.
"""
import json
from datetime import datetime, timezone

import fix_runner as fr


# Real NY intervals for NAS100_USD (winter EST = UTC-5):
#   Monday-Friday sessions open at 18:00 NY (23:00 UTC) and close 16:50 NY (21:50 UTC).
#   Using Sunday 00:00 NY = 0s:
#     Sun 18:00 (64800) .. Mon 16:50 (147000)
#     Mon 18:00 (151200).. Tue 16:50 (233400)
#     Tue 18:00 (237600).. Wed 16:50 (319800)
#     Wed 18:00 (324000).. Thu 16:50 (406200)
#     Thu 18:00 (410400).. Fri 16:50 (492600)
NY_IVS = [
    (64800, 147000), (151200, 233400), (237600, 319800),
    (324000, 406200), (410400, 492600),
]

# Real HK33_HKD schedule (Europe/Bucharest, winter EET = UTC+2):
#   04:15-07:00, 09:00-11:30, 12:15-21:59 Bucharest -> 02:15-05:00 UTC first session.
#   Wednesday = day 3 from Sunday (3 * 86400 = 259200):
#     Wed 04:15 Bucharest = 259200 + 4*3600 + 15*60 = 274500 (02:15 UTC)
#     Wed 07:00 Bucharest = 259200 + 7*3600 = 284400 (05:00 UTC)
HK_IVS = [
    (259200 + 4 * 3600 + 15 * 60, 259200 + 7 * 3600),
    (259200 + 9 * 3600, 259200 + 11 * 3600 + 30 * 60),
    (259200 + 12 * 3600 + 15 * 60, 259200 + 21 * 3600 + 59 * 60),
]


class _Ad:
    def __init__(self, ivs, tz, entry_ok=True, stop_ok=True, fill_px=None, spread_pct=None):
        self._ivs = ivs
        self._tz = tz
        self._entry_ok = entry_ok
        self._stop_ok = stop_ok
        self._fill_px = fill_px
        self._spread_pct = spread_pct
        self.calls = []
        self.open_ids = {}

    def live_spread_pct(self):
        return self._spread_pct

    def session_schedule(self):
        return self._ivs, self._tz

    def open_pos_ids(self):
        return dict(self.open_ids)

    def execute_order(self, signed_units, tag, stop_loss=None):
        self.calls.append(('open', signed_units, tag, stop_loss))
        if not self._entry_ok:
            return None
        pid = f'P-{len(self.calls)}'
        self.open_ids[pid] = True
        return pid

    def position_entry(self, pid):
        return self._fill_px

    def place_stop(self, pid, units, side, stop_px):
        self.calls.append(('stop', pid, units, side, round(stop_px, 4)))
        return {'ord_status': '0', 'ref': pid} if self._stop_ok else {'ord_status': '8', 'reject': 'BAD_STOP'}

    def close_position(self, pid, units, side):
        self.calls.append(('close', pid, units, side))
        self.open_ids.pop(pid, None)
        return {'ord_status': '2'}

    def cancel_stop(self, ref, side):
        self.calls.append(('cancel', ref, side))
        return {'ord_status': '4'}


class _Price:
    def __init__(self, px):
        self.px = px

    def get_current_price(self):
        return self.px


def _carried(side=1, stop=95.0, units=10.0, day='2026-12-22'):
    return {
        'signal': 0, 'pos_id': None, 'units': 0.0, 'side': 0,
        'stop': None, 'stop_ref': None,
        'carry_stop': stop, 'carry_units': units,
        'carry_side': side, 'carry_entry': 100.0, 'carry_day': day,
    }


def _env(monkeypatch, tmp_path):
    rf_file = tmp_path / 'roll_flat_state.json'
    st_file = tmp_path / 'fix_runner_state.json'
    hl_file = tmp_path / 'trading_halt.json'
    df_file = tmp_path / 'deferred_actions.json'
    monkeypatch.setattr(fr, 'ROLL_FLAT', True)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN', True)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_DELAY', 5)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_BACKOFF', 300)
    monkeypatch.setattr(fr, 'ROLL_FLAT_LEAD', 25)
    monkeypatch.setattr(fr, 'ROLL_FLAT_FILE', str(rf_file))
    monkeypatch.setattr(fr, 'STATE_FILE', str(st_file))
    monkeypatch.setattr(fr, 'HALT_FILE', str(hl_file))
    monkeypatch.setattr(fr, 'DEFER_FILE', str(df_file))
    monkeypatch.setattr(fr, 'VENUE', 'ctrader')
    monkeypatch.setattr(fr, 'GUARD_ENABLED', True)
    monkeypatch.setattr(fr, 'PROP_MAX_OPEN_RISK', 0.0)
    monkeypatch.setattr(fr, '_SESSION_CACHE', {})
    monkeypatch.setattr(fr, '_REOPEN_BACKOFF', {})
    monkeypatch.setattr(fr, 'size_units', lambda *a, **k: (10.0, (1.0, 1.0)))
    monkeypatch.setattr(fr, 'min_lot_implied_risk', lambda *a, **k: (1.0, (1.0, 1.0), 0.004))
    monkeypatch.setattr(fr, 'q2usd', lambda inst: 1.0)
    monkeypatch.setattr(fr, 'maybe_reconcile', lambda *a, **k: None)
    return rf_file, st_file, hl_file, df_file


def test_default_roll_flat_lead_is_25(monkeypatch):
    # Verify default value without env override (module constant at import).
    assert fr.ROLL_FLAT_LEAD == 25


def test_session_start_across_ny_and_hk():
    # Tue Dec 22, 2026 23:05 UTC = Tue 18:05 NY (5 min after Tue 18:00 NY = 23:00 UTC open)
    t_ny_open = datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc)
    assert fr.session_start(t_ny_open, NY_IVS, 'America/New_York') == datetime(
        2026, 12, 22, 23, 0, tzinfo=timezone.utc)
    # HK33 is shut at 23:05 UTC (01:05 Bucharest)
    assert fr.session_start(t_ny_open, HK_IVS, 'Europe/Bucharest') is None
    # Wed Dec 23, 2026 02:20 UTC = Wed 04:20 Bucharest (5 min after 02:15 UTC open)
    t_hk_open = datetime(2026, 12, 23, 2, 20, tzinfo=timezone.utc)
    assert fr.session_start(t_hk_open, HK_IVS, 'Europe/Bucharest') == datetime(
        2026, 12, 23, 2, 15, tzinfo=timezone.utc)


def test_latest_uses_broker_day_after_midnight_roll(monkeypatch):
    captured = {}

    def fake_get(inst, start, end, granularity='D'):
        captured['end'] = end
        import pandas as pd
        return pd.DataFrame({
            'date': pd.date_range('2026-12-01', periods=20, freq='D'),
            'open': [100.0] * 20, 'high': [101.0] * 20,
            'low': [99.0] * 20, 'close': [100.0] * 20,
        })

    monkeypatch.setattr(fr, 'get_candles_date_range', fake_get)
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'tf': 'D', 'arch': 'standard',
           'instrument2': None, 'params': {'atr_window': 5},
           'fn': lambda df, p: [1] * len(df)}

    # Winter: Tue Dec 22 23:05 UTC = broker Wed Dec 23 01:05 -> end = 2026-12-22
    fr.latest(slv, now=datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc))
    assert captured['end'] == '2026-12-22'
    # Same broker day at 01:15 UTC Wed Dec 23 -> identical end = 2026-12-22
    fr.latest(slv, now=datetime(2026, 12, 23, 1, 15, tzinfo=timezone.utc))
    assert captured['end'] == '2026-12-22'


def test_multi_market_staggered_reopen_nas_then_hk(monkeypatch, tmp_path):
    rf_file, st_file, _, _ = _env(monkeypatch, tmp_path)
    # Latch written Tue Dec 22 at 21:35 UTC (broker day 2026-12-22)
    rf_file.write_text(json.dumps({
        'day': '2026-12-22', 'closed': ['nas_x', 'hk_x'],
        'at': '2026-12-22T21:35:00+00:00',
    }))
    sleeves = [
        {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1},
        {'sid': 'hk_x', 'inst': 'HK33_HKD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1},
    ]
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22'),
             'hk_x': _carried(1, 190.0, 5.0, '2026-12-22')}
    ad_nas = _Ad(NY_IVS, 'America/New_York')
    ad_hk = _Ad(HK_IVS, 'Europe/Bucharest')
    adapters = {
        'fix': {'NAS100_USD': ad_nas, 'HK33_HKD': ad_hk},
        'price': {'NAS100_USD': _Price(102.0), 'HK33_HKD': _Price(200.0)},
        'equity': lambda: 100_000.0,
    }
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0 if s['sid'] == 'nas_x' else 200.0, 1.0, 1.0))

    # 1) 23:02 UTC (only 2m after NY open, < 5m delay) -> neither reopens
    assert fr.roll_flat_reopen(sleeves, state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 2, tzinfo=timezone.utc)) is None
    assert ad_nas.calls == [] and ad_hk.calls == []

    # 2) 23:05 UTC (5m after NY open, HK still shut) -> ONLY NAS100 resumes!
    handled = fr.roll_flat_reopen(sleeves, state, adapters, True,
                                  now=datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc))
    assert handled == ['nas_x']
    assert [c[0] for c in ad_nas.calls] == ['open', 'stop']
    assert ad_nas.calls[1][4] == 95.0        # carried stop preserved!
    assert state['nas_x']['pos_id'] == 'P-1'
    assert ad_hk.calls == []                 # HK stayed untouched while shut
    assert state['hk_x']['pos_id'] is None
    latch = json.loads(rf_file.read_text())
    assert latch['reopened_sids'] == ['nas_x']
    assert latch['reopened'] is False

    # 3) 01:15 UTC pass runs -> NAS already open (no double open!)
    fr.run_once([sleeves[0]], state, True, adapters, trade=True)
    assert len(ad_nas.calls) == 2            # still just the single open + stop

    # 4) 02:20 UTC (5m after HK opens at 02:15 UTC) -> HK resumes with carried stop!
    handled2 = fr.roll_flat_reopen(sleeves, state, adapters, True,
                                   now=datetime(2026, 12, 23, 2, 20, tzinfo=timezone.utc))
    assert handled2 == ['hk_x']
    assert [c[0] for c in ad_hk.calls] == ['open', 'stop']
    assert ad_hk.calls[1][4] == 190.0        # carried stop preserved!
    latch2 = json.loads(rf_file.read_text())
    assert latch2['reopened_sids'] == ['hk_x', 'nas_x']
    assert latch2['reopened'] is True

    # 5) Further poll is a clean no-op
    assert fr.roll_flat_reopen(sleeves, state, adapters, True,
                               now=datetime(2026, 12, 23, 2, 25, tzinfo=timezone.utc)) is None


def test_signal_exit_or_flip_skips_reopen_without_wasting_rt(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    ad = _Ad(NY_IVS, 'America/New_York')
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(100.0)}, 'equity': lambda: 100_000.0}

    # New bar flipped signal from +1 to 0
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (0, 100.0, 1.0, 1.0))
    handled = fr.roll_flat_reopen([slv], state, adapters, True,
                                  now=datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc))
    assert handled == ['nas_x']
    assert ad.calls == []
    assert state['nas_x'] == fr.FLAT(0)
    assert 'carry_stop' not in state['nas_x']


def test_stopped_out_while_flat_preserves_signal(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    ad = _Ad(NY_IVS, 'America/New_York')
    # Live price fell to 94.0 (below carried stop 95.0)
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(94.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 94.0, 1.0, 1.0))

    handled = fr.roll_flat_reopen([slv], state, adapters, True,
                                  now=datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc))
    assert handled == ['nas_x']
    assert ad.calls == []
    assert state['nas_x'] == fr.FLAT(1)      # signal preserved -> stays flat


def test_guard_halt_blocks_reopen(monkeypatch, tmp_path):
    rf_file, _, hl_file, _ = _env(monkeypatch, tmp_path)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    # Broker day at 2026-12-22 23:05 UTC is 2026-12-23
    hl_file.write_text(json.dumps({'kind': 'daily', 'day': '2026-12-23', 'dd': -0.025}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    ad = _Ad(NY_IVS, 'America/New_York')
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(102.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0, 1.0, 1.0))

    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc)) is None
    assert ad.calls == []


def test_entry_reject_backs_off_preserves_carry_and_retries(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    ad = _Ad(NY_IVS, 'America/New_York', entry_ok=False)
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(102.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0, 1.0, 1.0))

    # 1) First attempt rejected -> carry preserved, latch still unconsumed
    t0 = datetime(2026, 12, 22, 23, 5, tzinfo=timezone.utc)
    assert fr.roll_flat_reopen([slv], state, adapters, True, now=t0) == []
    assert state['nas_x']['carry_stop'] == 95.0
    assert len(ad.calls) == 1

    # 2) 60s later -> inside 300s backoff -> no broker spam
    t1 = datetime(2026, 12, 22, 23, 6, tzinfo=timezone.utc)
    assert fr.roll_flat_reopen([slv], state, adapters, True, now=t1) is None
    assert len(ad.calls) == 1

    # 3) 6 min later, venue accepts -> resumes cleanly with carried stop
    ad._entry_ok = True
    t2 = datetime(2026, 12, 22, 23, 11, tzinfo=timezone.utc)
    assert fr.roll_flat_reopen([slv], state, adapters, True, now=t2) == ['nas_x']
    assert state['nas_x']['pos_id'] is not None
    assert state['nas_x']['stop'] == 95.0


def test_never_fires_on_weekend_or_inside_next_preroll_window(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    rf_file.write_text(json.dumps({'day': '2026-12-25', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-25')}
    ad = _Ad([], 'America/New_York')
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(102.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0, 1.0, 1.0))

    # Broker Saturday (Fri 23:05 UTC = Sat 01:05 broker) -> refused
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 25, 23, 5, tzinfo=timezone.utc)) is None
    # Inside next day's 25m pre-roll close window (Mon Dec 28 21:40 UTC) -> refused
    rf_file.write_text(json.dumps({'day': '2026-12-25', 'closed': ['nas_x']}))
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 28, 21, 40, tzinfo=timezone.utc)) is None
    assert ad.calls == []


def test_spread_calm_gate_waits_until_spread_narrows_or_wait_cap_expires(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_MAX_SPREAD_MULT', 2.0)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_SPREAD_WAIT', 25)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    # NAS100_USD baseline CTRADER_SPREAD_PCT = 0.0000714 -> 2x cap = 0.0001428
    ad = _Ad(NY_IVS, 'America/New_York', spread_pct=0.0002500)  # ~3.5x baseline (wide!)
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(102.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0, 1.0, 1.0))

    # 1) 23:06 UTC (6m after open): spread 3.5x > 2.0x -> waits, no order sent
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 6, tzinfo=timezone.utc)) is None
    assert ad.calls == []

    # 2) 23:10 UTC (10m after open): spread calms to 1.4x baseline -> reopens immediately!
    ad._spread_pct = 0.0001000
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 10, tzinfo=timezone.utc)) == ['nas_x']
    assert [c[0] for c in ad.calls] == ['open', 'stop']


def test_spread_calm_gate_proceeds_after_max_wait_cap(monkeypatch, tmp_path):
    rf_file, _, _, _ = _env(monkeypatch, tmp_path)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_MAX_SPREAD_MULT', 2.0)
    monkeypatch.setattr(fr, 'ROLL_FLAT_REOPEN_SPREAD_WAIT', 25)
    rf_file.write_text(json.dumps({'day': '2026-12-22', 'closed': ['nas_x']}))
    slv = {'sid': 'nas_x', 'inst': 'NAS100_USD', 'params': {'stop_mult': 2}, 'ws': 1, 'decay_kelly_scale': 1}
    state = {'nas_x': _carried(1, 95.0, 10.0, '2026-12-22')}
    ad = _Ad(NY_IVS, 'America/New_York', spread_pct=0.0002500)  # persistently wide
    adapters = {'fix': {'NAS100_USD': ad}, 'price': {'NAS100_USD': _Price(102.0)}, 'equity': lambda: 100_000.0}
    monkeypatch.setattr(fr, 'latest', lambda s, now=None: (1, 102.0, 1.0, 1.0))

    # 23:24 UTC (24m < 25m cap): still waiting
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 24, tzinfo=timezone.utc)) is None
    # 23:25 UTC (25m == cap): proceeds anyway so sleeve doesn't sit flat all night
    assert fr.roll_flat_reopen([slv], state, adapters, True,
                               now=datetime(2026, 12, 22, 23, 25, tzinfo=timezone.utc)) == ['nas_x']
    assert [c[0] for c in ad.calls] == ['open', 'stop']


def test_ctrader_exec_live_spread_pct():
    import ctrader_exec

    class _Cli:
        def get_price(self, sid):
            return 25000.0, 25002.0

    ad = ctrader_exec.CTraderExecAdapter.__new__(ctrader_exec.CTraderExecAdapter)
    ad.symbol_id = 106
    ad.client = _Cli()
    sp = ad.live_spread_pct()
    assert abs(sp - (2.0 / 25001.0)) < 1e-12

