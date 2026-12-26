"""Tests for the broker adapter abstraction and cTrader symbol mapping."""
import pytest
from ctrader_adapter import (
    OandaAdapter,
    CTraderAdapter,
    BrokerAdapter,
    get_broker_adapter,
    _CTRADER_SYMBOL_MAP,
    _CTRADER_TF_MAP,
)


def test_broker_adapter_is_abstract():
    with pytest.raises(TypeError):
        BrokerAdapter('EUR_USD')


def test_oanda_adapter_is_broker_adapter():
    adapter = OandaAdapter('EUR_USD')
    assert isinstance(adapter, BrokerAdapter)
    assert adapter.instrument == 'EUR_USD'


def test_factory_defaults_to_oanda(monkeypatch):
    monkeypatch.delenv('BROKER', raising=False)
    adapter = get_broker_adapter('EUR_USD')
    assert isinstance(adapter, OandaAdapter)


def test_factory_ctrader_requires_env(monkeypatch):
    monkeypatch.setenv('BROKER', 'ctrader')
    monkeypatch.delenv('CTRADER_CLIENT_ID', raising=False)
    with pytest.raises(KeyError):
        get_broker_adapter('EUR_USD')


def test_symbol_map_covers_all_traded_instruments():
    required = [
        'EUR_USD', 'GBP_USD', 'USD_CHF', 'GBP_JPY', 'EUR_JPY', 'EUR_GBP',
        'AUD_USD', 'NZD_USD', 'USD_CAD',
        'NAS100_USD', 'SPX500_USD', 'DE30_EUR', 'AU200_AUD',
        'XAG_USD', 'XAU_USD', 'XCU_USD', 'XPT_USD', 'XPD_USD',
        'BTC_USD', 'LTC_USD', 'WHEAT_USD', 'WTICO_USD', 'SOYBN_USD',
        'NATGAS_USD', 'HK33_HKD',
    ]
    for inst in required:
        assert inst in _CTRADER_SYMBOL_MAP, f'{inst} missing from symbol map'


def test_timeframe_map():
    assert _CTRADER_TF_MAP['D'] == 7
    assert _CTRADER_TF_MAP['H1'] == 5
    assert _CTRADER_TF_MAP['M30'] == 4


def test_oanda_quote_to_usd_rate_usd_pair():
    adapter = OandaAdapter('EUR_USD')
    assert adapter.quote_to_usd_rate() == 1.0


def test_oanda_quote_to_usd_rate_unknown_quote():
    adapter = OandaAdapter('FOO_BAR')
    assert adapter.quote_to_usd_rate() == 1.0


def test_ltcusd_mapped_in_ctrader_symbols_and_fix_ids():
    import ast
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    data = json.loads((root / 'ctrader_symbols.json').read_text())
    assert 'LTC_USD' in data['instruments']
    assert 'LTC_USD' not in data.get('unmapped_but_available', {})
    spec = data['instruments']['LTC_USD']
    assert spec['symbol_id'] == 127
    assert spec['ctrader_name'] == 'LTCUSD'
    assert spec['min_volume'] == 1
    assert spec['step_volume'] == 1

    # Keep _FIX_SYMBOL_ID in sync so scripts/build_ctrader_symbols.py preserves LTC_USD
    tree = ast.parse((root / 'fix_adapter.py').read_text())
    fix_ids = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == '_FIX_SYMBOL_ID':
                    fix_ids = ast.literal_eval(node.value)
    assert fix_ids is not None and fix_ids.get('LTC_USD') == '127'
