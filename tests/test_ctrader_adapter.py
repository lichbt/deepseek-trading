"""Tests for the broker adapter abstraction and cTrader symbol mapping."""
import pytest
from ctrader_adapter import (
    OandaAdapter,
    BrokerAdapter,
)


def test_broker_adapter_is_abstract():
    with pytest.raises(TypeError):
        BrokerAdapter('EUR_USD')


def test_oanda_adapter_is_broker_adapter():
    adapter = OandaAdapter('EUR_USD')
    assert isinstance(adapter, BrokerAdapter)
    assert adapter.instrument == 'EUR_USD'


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
