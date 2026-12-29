import fix_runner


class FakeSession:
    def __init__(self):
        self.rate = {}
        self.quotes = {}
        self.positions = {}

    def open_pos_ids(self):
        return {'p1': 1000}


class FakeAdapter:
    symbol = 'EURUSD'

    def __init__(self):
        self.fix = FakeSession()

    def open_pos_ids(self):
        return {'p1': 1000}

    def cancel_stop(self, ref, side):
        pass

    def close_position(self, pos_id, units, side):
        return {'ord_status': '8', 'reject': 'MARKET_CLOSED'}


class FakePrice:
    def get_current_price(self):
        return 1.0


def test_rejected_close_keeps_state(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_runner, 'STATE_FILE', str(tmp_path / 'state.json'))
    sleeve = {
        'sid': 's1', 'inst': 'EUR_USD', 'params': {'stop_mult': 2},
        'fn': lambda df, params: [0], 'ws': 1, 'decay_kelly_scale': 1,
    }
    state = {'s1': {'signal': 1, 'pos_id': 'p1', 'units': 1000, 'side': 1,
                    'stop': 0.5, 'stop_ref': {'clid': 'c'}}}
    fake = FakeAdapter()
    monkeypatch.setattr(fix_runner, 'latest', lambda s: (0, 1.0, 0.01, 1.0))
    monkeypatch.setattr(fix_runner, 'size_units', lambda *a, **k: (1000, (1000, 1000)))
    monkeypatch.setattr(fix_runner, 'min_lot_implied_risk', lambda *a, **k: (1000, (1000, 1000), 0.01))
    fix_runner.run_once([sleeve], state, live=True, adapters={
        'fix': {'EUR_USD': fake},
        'price': {'EUR_USD': FakePrice()},
        'equity': lambda: 2500,
    })
    assert state['s1']['pos_id'] == 'p1'


def test_software_stop_cancels_broker_stop_before_close(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_runner, 'STATE_FILE', str(tmp_path / 'state.json'))
    sleeve = {
        'sid': 's1', 'inst': 'EUR_USD', 'params': {'stop_mult': 2},
        'fn': lambda df, params: [0], 'ws': 1, 'decay_kelly_scale': 1,
    }
    state = {'s1': {'signal': 1, 'pos_id': 'p1', 'units': 1000, 'side': 1,
                    'stop': 1.1, 'stop_ref': {'clid': 'c', 'order_id': 'o'}}}
    fake = FakeAdapter()
    calls = []
    fake.cancel_stop = lambda ref, side: calls.append(('cancel', ref, side)) or {'ord_status': '4'}
    fake.close_position = lambda pos_id, units, side: calls.append(('close', pos_id, units, side)) or {'ord_status': '2'}
    monkeypatch.setattr(fix_runner, 'latest', lambda s: (1, 1.0, 0.01, 1.0))
    monkeypatch.setattr(fix_runner, 'min_lot_implied_risk', lambda *a, **k: (1000, (1000, 1000), 0.01))
    fix_runner.run_once([sleeve], state, live=True, adapters={
        'fix': {'EUR_USD': fake},
        'price': {'EUR_USD': FakePrice()},
        'equity': lambda: 2500,
    })
    assert [call[0] for call in calls] == ['cancel', 'close']
    assert state['s1']['pos_id'] is None


def test_software_stop_keeps_state_when_cancel_unconfirmed(monkeypatch, tmp_path):
    monkeypatch.setattr(fix_runner, 'STATE_FILE', str(tmp_path / 'state.json'))
    sleeve = {
        'sid': 's1', 'inst': 'EUR_USD', 'params': {'stop_mult': 2},
        'fn': lambda df, params: [0], 'ws': 1, 'decay_kelly_scale': 1,
    }
    state = {'s1': {'signal': 1, 'pos_id': 'p1', 'units': 1000, 'side': 1,
                    'stop': 1.1, 'stop_ref': {'clid': 'c', 'order_id': 'o'}}}
    fake = FakeAdapter()
    fake.cancel_stop = lambda ref, side: None
    fake.close_position = lambda *args: (_ for _ in ()).throw(AssertionError('close raced cancel'))
    monkeypatch.setattr(fix_runner, 'latest', lambda s: (1, 1.0, 0.01, 1.0))
    monkeypatch.setattr(fix_runner, 'min_lot_implied_risk', lambda *a, **k: (1000, (1000, 1000), 0.01))
    fix_runner.run_once([sleeve], state, live=True, adapters={
        'fix': {'EUR_USD': fake},
        'price': {'EUR_USD': FakePrice()},
        'equity': lambda: 2500,
    })
    assert state['s1']['pos_id'] == 'p1'


def test_boot_retries_broker_handshake_instead_of_exiting():
    """2026-11-08: one cTrader auth timeout crashed the container 5x, Zeabur then
    suspended the service and DELETED the deployment — 22h with no book. A failed
    handshake must cost a minute, not the runner."""
    calls = []

    def build(_sleeves):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError('cTrader auth timed out after 20s')
        return {'fix': {'EUR_USD': object()}}

    out = fix_runner.build_live_adapters_retrying(
        None, build=build, sleep=lambda s: None)
    assert len(calls) == 3 and set(out) == {'fix'} and 'EUR_USD' in out['fix']


def test_ctrader_nav_retries_transient_timeouts_and_calls_start():
    """2026-12-29 01:15Z: a single 10s get_trader() TimeoutError aborted the whole
    daily pass after trade_now had already been consumed. Retrying with start()
    recovers both transient jitter and a transport discarded by REQUEST_REBUILD_AFTER."""
    starts = []
    calls = []

    class _FlakyClient:
        def start(self):
            starts.append(1)
            return self

        def get_trader(self):
            calls.append(1)
            if len(calls) < 3:
                raise TimeoutError("cTrader request timed out: (10, 'Deferred')")
            return {'balance': 101500.0}

        def get_unrealized_pnl(self):
            return {1: {'net': -250.0}}

    slept = []
    nav = fix_runner._ctrader_nav(_FlakyClient(), tries=3, delay=1.5, sleep=slept.append)
    assert nav == 101250.0
    assert len(starts) == 3
    assert len(calls) == 3
    assert slept == [1.5, 3.0]


def test_ctrader_nav_raises_after_exhausting_retries():
    class _DeadClient:
        def get_trader(self):
            raise TimeoutError('still timed out')

    try:
        fix_runner._ctrader_nav(_DeadClient(), tries=2, delay=0.1, sleep=lambda _: None)
    except TimeoutError as exc:
        assert 'still timed out' in str(exc)
    else:
        raise AssertionError('expected TimeoutError after exhausting retries')


def test_fetch_open_pos_ids_retries_transient_timeouts():
    attempts = []

    class _FlakyOpenIds(FakeAdapter):
        def open_pos_ids(self):
            attempts.append(1)
            if len(attempts) < 2:
                raise TimeoutError('transient timeout')
            return {'p1': 1000}

    got = fix_runner._fetch_open_pos_ids(
        {'fix': {'EUR_USD': _FlakyOpenIds()}}, tries=3, delay=0.0, sleep=lambda _: None,
    )
    assert got == {'p1': 1000}
    assert len(attempts) == 2


def test_failed_open_pos_ids_does_not_wipe_positions_or_cancel_stops(monkeypatch, tmp_path):
    """If open_pos_ids() times out on every retry, run_once must receive None (not {})
    and skip broker-absence reconciliation rather than cancelling every broker stop
    and wiping live positions to FLAT."""
    real_fetch = fix_runner._fetch_open_pos_ids
    monkeypatch.setattr(fix_runner, 'STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(fix_runner, 'latest', lambda s: (1, 1.0, 0.01, 1.0))
    monkeypatch.setattr(fix_runner, 'min_lot_implied_risk', lambda *a, **k: (1000, (1000, 1000), 0.01))

    attempts = []

    class _FlakyOpenIds(FakeAdapter):
        def open_pos_ids(self):
            attempts.append(1)
            raise TimeoutError('reconcile timed out')

        def cancel_stop(self, ref, side):
            raise AssertionError('must NOT cancel broker stop when open_pos_ids failed')

    monkeypatch.setattr(
        fix_runner, '_fetch_open_pos_ids',
        lambda adapters: real_fetch(adapters, tries=3, delay=0.0, sleep=lambda _: None),
    )

    sleeve = {
        'sid': 's1', 'inst': 'EUR_USD', 'params': {'stop_mult': 2},
        'fn': lambda df, params: [1], 'ws': 1, 'decay_kelly_scale': 1,
    }
    state = {'s1': {'signal': 1, 'pos_id': 'p1', 'units': 1000, 'side': 1,
                    'stop': 0.5, 'stop_ref': {'ord_status': '0', 'ref': 'p1'}}}

    fix_runner.run_once([sleeve], state, live=True, adapters={
        'fix': {'EUR_USD': _FlakyOpenIds()},
        'price': {'EUR_USD': FakePrice()},
        'equity': lambda: 2500.0,
    })
    assert len(attempts) == 3
    assert state['s1']['pos_id'] == 'p1'
    assert state['s1']['stop_ref'] == {'ord_status': '0', 'ref': 'p1'}
