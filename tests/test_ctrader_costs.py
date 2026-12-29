"""Tests for ctrader_costs, boot-time cost-card capture, and book_simulator facade."""
import json
import sys
from types import SimpleNamespace

import pytest

import book_simulator as BS
import ctrader_costs as CC
import fix_runner
import oanda_book_simulator as S


@pytest.fixture(autouse=True)
def _clean_cost_card_env(monkeypatch, tmp_path):
    # Ensure tests don't accidentally pick up a host /data/ctrader_cost_card.json
    monkeypatch.setenv('CTRADER_COST_CARD_PATH', str(tmp_path / 'nonexistent_card.json'))
    CC.clear_cost_card_cache()
    yield
    CC.clear_cost_card_cache()


def test_decode_commission_all_types():
    assert CC.decode_commission(0, 1) == ('pct_notional', 0.0)
    # Type 2: USD_PER_LOT — FX $2/100k base units (raw=200, lot_size=10_000_000)
    kind, rate = CC.decode_commission(200, 2, lot_size=10_000_000)
    assert kind == 'per_base_unit'
    assert rate == pytest.approx(2e-5)
    # Type 3: PCT_OF_VALUE — crypto $30/$100k notional (raw=3000)
    kind, rate = CC.decode_commission(3000, 3)
    assert kind == 'pct_notional'
    assert rate == pytest.approx(3e-4)
    # Type 1: USD_PER_MILLION — $25/$1M notional (raw=2500)
    kind, rate = CC.decode_commission(2500, 1)
    assert kind == 'pct_notional'
    assert rate == pytest.approx(2.5e-5)
    assert CC.decode_commission(None, 3) is None


def test_parse_symbol_cost_payload_pips_and_percentage():
    sym_pips = SimpleNamespace(
        symbolId=127, pipPosition=4, lotSize=100,
        swapLong=-350.0, swapShort=-350.0,
        swapCalculationType=0, swapRollover3Days=0,
        commission=3000, commissionType=3,
    )
    row = CC.parse_symbol_cost_payload(sym_pips)
    assert row['symbol_id'] == 127
    assert row['swap_per_unit_day_quote'] == pytest.approx(-0.035)
    assert row['swap_pct_notional_day'] is None
    assert row['commission'] == ['pct_notional', pytest.approx(3e-4)]

    sym_pct = SimpleNamespace(
        symbolId=140, pipPosition=2, lotSize=100,
        swapLong=-25.0, swapShort=-25.0,
        swapCalculationType=1, swapRollover3Days=5,
        commission=0, commissionType=1,
    )
    row_pct = CC.parse_symbol_cost_payload(sym_pct)
    assert row_pct['swap_per_unit_day_quote'] is None
    assert row_pct['swap_pct_notional_day'] == pytest.approx(-0.25 / 365.0)
    assert row_pct['commission'] == ['pct_notional', 0.0]


def test_broker_cost_card_fills_uncosted_instruments_without_overriding_measured(
    monkeypatch, tmp_path,
):
    card_path = tmp_path / 'ctrader_cost_card.json'
    doc = CC.build_cost_card_document({
        'SOL_USD': {
            'symbol_id': 133,
            'swap_per_unit_day_quote': -0.04,
            'swap_pct_notional_day': None,
            'commission': ['pct_notional', 3e-4],
        },
        'CN50_USD': {
            'symbol_id': 150,
            'swap_per_unit_day_quote': None,
            'swap_pct_notional_day': -0.0002,
            'commission': ['pct_notional', 0.0],
        },
        'EUR_JPY_SYNTH': {
            'symbol_id': 999,
            'swap_per_unit_day_quote': -0.02,
            'swap_pct_notional_day': None,
            'commission': ['per_base_unit', 2e-5],
        },
        # Attempt to override a measured symbol: hardcoded measured table must still win
        'NAS100_USD': {
            'symbol_id': 114,
            'swap_per_unit_day_quote': -999.0,
            'swap_pct_notional_day': None,
            'commission': ['pct_notional', 0.5],
        },
    }, account_id=48171893)
    card_path.write_text(json.dumps(doc))
    monkeypatch.setenv('CTRADER_COST_CARD_PATH', str(card_path))
    CC.clear_cost_card_cache()

    assert CC.is_swap_costed('SOL_USD')
    assert CC.is_commission_costed('SOL_USD')
    assert CC.is_swap_costed('CN50_USD')
    assert CC.is_commission_costed('CN50_USD')
    assert not CC.is_swap_costed('TOTALLY_UNKNOWN')
    assert not CC.is_commission_costed('TOTALLY_UNKNOWN')

    # SOL_USD (USD-quoted per-unit from card)
    assert S.swap_charge('SOL_USD', 10.0, 50.0, 1.0, 2, False) == pytest.approx(-0.8)
    assert S._commission('SOL_USD', 10.0, 50.0, 1.0, venue='ctrader', sides=1) == pytest.approx(0.15)

    # CN50_USD (pct-notional from card)
    assert S.swap_charge('CN50_USD', 2.0, 13000.0, 1.0, 1, False) == pytest.approx(-5.2)
    assert S._commission('CN50_USD', 2.0, 13000.0, 1.0, venue='ctrader', sides=1) == pytest.approx(0.0)

    # Non-USD-quoted card symbol applies quote_to_usd
    assert S.swap_charge('EUR_JPY_SYNTH', 1000.0, 160.0, 0.0065, 1, False) == pytest.approx(-0.13)

    # Hardcoded measured table beats card override
    assert S.swap_charge('NAS100_USD', 1.0, 20000.0, 1.0, 1, False) == pytest.approx(-3.577)
    assert S._commission('NAS100_USD', 1.0, 20000.0, 1.0, venue='ctrader', sides=1) == 0.0


def test_dump_venue_cost_card_writes_atomically_and_never_raises(monkeypatch, tmp_path):
    class _FakeReq:
        def __init__(self):
            self.ctidTraderAccountId = None
            self.symbolId = []

    fake_pb2 = SimpleNamespace(ProtoOASymbolByIdReq=_FakeReq)
    monkeypatch.setitem(sys.modules, 'ctrader_open_api', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'ctrader_open_api.messages', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'ctrader_open_api.messages.OpenApiMessages_pb2', fake_pb2)

    class _FakeClient:
        account_id = 48171893

        def send(self, req, timeout=15):
            assert req.ctidTraderAccountId == 48171893
            assert req.symbolId == [127]
            return SimpleNamespace(symbol=[SimpleNamespace(
                symbolId=127, pipPosition=4, lotSize=100,
                swapLong=-350.0, swapShort=-350.0,
                swapCalculationType=0, swapRollover3Days=0,
                commission=3000, commissionType=3,
            )])

    out_path = tmp_path / 'ctrader_cost_card.json'
    syms = {'instruments': {'LTC_USD': {'symbol_id': 127, 'pip_position': 4, 'lot_size': 100}}}
    got = fix_runner.dump_venue_cost_card(_FakeClient(), syms, out_path=out_path)
    assert 'LTC_USD' in got
    assert out_path.is_file()
    saved = json.loads(out_path.read_text())
    assert saved['account_id'] == 48171893
    assert saved['instruments']['LTC_USD']['commission'] == ['pct_notional', pytest.approx(3e-4)]

    # Diagnostic failures must be swallowed so trading boot is never blocked
    class _BoomClient:
        account_id = 48171893

        def send(self, req, timeout=15):
            raise RuntimeError('broker timeout')

    assert fix_runner.dump_venue_cost_card(_BoomClient(), syms, out_path=tmp_path / 'x.json') == {}


def test_ltcusd_hardcoded_costs_without_cost_card():
    assert CC.is_swap_costed('LTC_USD')
    assert CC.is_commission_costed('LTC_USD')
    assert 'LTC_USD' in CC.SWAP_DERIVED
    assert 'LTC_USD' in CC.SWAP_SEVEN_DAY_NO_TRIPLE
    # Card 2026-12-28: swapLong/Short -7600 @pip 4 -> -0.76 USD/LTC/day
    assert S.swap_charge('LTC_USD', 10.0, 41.655, 1.0, 1, False) == pytest.approx(-7.6)
    # Card 2026-12-28 & live fill pos 5755192: 3e-4 per side ($0.7058 on 56.48u @ $41.655)
    assert S._commission('LTC_USD', 56.48, 41.655, 1.0, venue='ctrader', sides=1) == pytest.approx(0.70580232)
    assert S.historical_swap_pct_override()['LTC_USD'] == pytest.approx(-0.0095010)


def test_book_simulator_facade_exports():
    assert BS.costs is CC
    assert BS.swap_charge is CC.swap_charge
    assert BS.commission is CC.commission
    assert BS.load_sleeves is S.load_sleeves
    assert callable(BS.run)
    assert callable(BS.config_from)
    assert S.SWAP_PER_UNIT_DAY is CC.SWAP_PER_UNIT_DAY
    assert S.CTRADER_COMMISSION is CC.CTRADER_COMMISSION


def test_parse_symbol_cost_payload_captures_trading_mode_schedule_and_holidays():
    sym = SimpleNamespace(
        symbolId=124, pipPosition=2, lotSize=100,
        swapLong=-2.43, swapShort=-2.76,
        swapCalculationType=0, swapRollover3Days=5,
        commission=0, commissionType=1,
        tradingMode=1,
        enableShortSelling=False,
        scheduleTimeZone='America/New_York',
        schedule=[SimpleNamespace(startSecond=3600, endSecond=7200)],
        holiday=[SimpleNamespace(
            name='New Year', holidayDate=20454, isRecurring=True,
            startSecond=0, endSecond=86400, scheduleTimeZone='UTC',
        )],
    )
    row = CC.parse_symbol_cost_payload(sym)
    assert row['trading_mode'] == 1
    assert row['trading_mode_name'] == 'DISABLED_WITHOUT_PENDINGS_EXECUTION'
    assert row['enable_short_selling'] is False
    assert row['schedule_timezone'] == 'America/New_York'
    assert row['schedule'] == [[3600, 7200]]
    assert row['holidays'] == [{
        'name': 'New Year',
        'date_days': 20454,
        'recurring': True,
        'start_second': 0,
        'end_second': 86400,
        'timezone': 'UTC',
    }]


def test_dump_venue_cost_card_warns_on_disabled_or_no_short_symbol(monkeypatch, tmp_path, capsys):
    class _FakeReq:
        def __init__(self):
            self.ctidTraderAccountId = None
            self.symbolId = []

    fake_pb2 = SimpleNamespace(ProtoOASymbolByIdReq=_FakeReq)
    monkeypatch.setitem(sys.modules, 'ctrader_open_api', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'ctrader_open_api.messages', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'ctrader_open_api.messages.OpenApiMessages_pb2', fake_pb2)

    class _FakeClient:
        account_id = 48171893

        def send(self, req, timeout=15):
            return SimpleNamespace(symbol=[
                SimpleNamespace(
                    symbolId=124, pipPosition=2, lotSize=100,
                    swapLong=-2.43, swapShort=-2.76,
                    swapCalculationType=0, swapRollover3Days=5,
                    commission=0, commissionType=1,
                    tradingMode=3, enableShortSelling=True,
                    scheduleTimeZone='America/New_York',
                    schedule=[SimpleNamespace(startSecond=100, endSecond=200)],
                ),
            ])

    out_path = tmp_path / 'ctrader_cost_card.json'
    syms = {'instruments': {'CN50_USD': {'symbol_id': 124, 'pip_position': 2, 'lot_size': 100}}}
    got = fix_runner.dump_venue_cost_card(
        _FakeClient(), syms, out_path=out_path, active_insts={'CN50_USD'},
    )
    assert got['CN50_USD']['trading_mode'] == 3
    assert got['CN50_USD']['trading_mode_name'] == 'CLOSE_ONLY_MODE'
    out = capsys.readouterr().out
    assert 'CN50_USD [LIVE BOOK]' in out
    assert 'CLOSE_ONLY_MODE' in out
