"""cTrader publishes schedule timezone America/New_York, not Europe/Bucharest.

2026-12-18: NAS100 and DE30 stayed open on the Friday roll because
`ctrader_exec.session_intervals` dropped `scheduleTimeZone` and `session_end`
read the New_York seconds as Bucharest. Friday 21:15 UTC looked shut, so both
roll-flat and weekend-flat skipped their windows.
"""
import json
from datetime import datetime, timezone

import fix_runner as fr

# Exact intervals from ProtoOASymbolByIdReq for NAS100_USD on 2026-12-18.
NY_INTERVALS = [
    (65100, 147000), (151500, 233400), (237900, 319800),
    (324300, 406200), (410700, 492600),
]
NOW = datetime(2026, 12, 18, 21, 15, tzinfo=timezone.utc)
FIRE = datetime(2026, 12, 18, 21, 45, tzinfo=timezone.utc)  # default 20m lead


class _Ad:
    def cancel_stop(self, ref, side):
        return {'ord_status': '4'}

    def close_position(self, pos_id, units, side):
        return {'ord_status': '2'}

    def place_stop(self, pid, units, side, px):
        return {'ord_status': '0'}

    def session_schedule(self):
        return NY_INTERVALS, 'America/New_York'


def test_adapter_returns_venue_timezone_with_intervals(monkeypatch):
    import ctrader_exec

    class _Sym:
        scheduleTimeZone = 'America/New_York'
        schedule = [type('I', (), {'startSecond': 65100, 'endSecond': 147000})()]

    class _Client:
        account_id = 1

        def send(self, req, timeout=15):
            return type('R', (), {'symbol': [_Sym()]})()

    ad = ctrader_exec.CTraderExecAdapter.__new__(ctrader_exec.CTraderExecAdapter)
    ad.symbol_id, ad.client = 1, _Client()
    assert ad.session_schedule() == ([(65100, 147000)], 'America/New_York')


def test_friday_session_end_uses_venue_timezone():
    end = fr.session_end(NOW, NY_INTERVALS, 'America/New_York')
    assert end == datetime(2026, 12, 18, 21, 50, tzinfo=timezone.utc)


def test_market_is_open_and_roll_flat_fires_on_friday(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, '_SESSION_CACHE', {})
    ad = _Ad()
    assert fr.market_shut('NAS100_USD', ad, FIRE) is False

    monkeypatch.setattr(fr, 'ROLL_FLAT', True)
    monkeypatch.setattr(fr, 'ROLL_FLAT_INSTS', {'NAS100_USD'})
    monkeypatch.setattr(fr, 'ROLL_FLAT_FILE', str(tmp_path / 'rf.json'))
    monkeypatch.setattr(fr, 'STATE_FILE', str(tmp_path / 'state.json'))
    state = {'nas_x': {'signal': 1, 'pos_id': 'P1', 'units': 1.0, 'side': 1,
                       'stop': 1.0, 'stop_ref': 'S1', 'inst': 'NAS100_USD'}}
    closed, failed = fr.roll_flat_close(
        state, {'fix': {'NAS100_USD': ad}, 'price': {}}, True, now=FIRE)
    assert closed == ['nas_x'] and failed == []
    assert json.load(open(tmp_path / 'rf.json'))['day'] == '2026-12-18'
