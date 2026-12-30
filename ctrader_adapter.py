"""
OANDA REST adapter + BrokerAdapter ABC.

Note: cTrader Open API execution lives in `ctrader_client.py` + `ctrader_exec.py`
(and legacy FIX execution in `fix_adapter.py`). `OandaAdapter` is kept for live
OANDA pricing/account reads in `fix_runner.py`.
"""

import os
from abc import ABC, abstractmethod
from typing import Optional, Dict

import requests


# ---------------------------------------------------------------------------
# Abstract broker interface
# ---------------------------------------------------------------------------

class BrokerAdapter(ABC):
    """Minimal broker interface shared by OandaAdapter and FixAdapter."""

    def __init__(self, instrument: str):
        self.instrument = instrument

    @abstractmethod
    def execute_order(self, units: float, comment: str,
                      stop_loss: Optional[float] = None) -> Optional[str]:
        """Place a market order. Returns trade/position ID or None."""

    @abstractmethod
    def get_current_price(self) -> Optional[float]:
        """Live mid price. None on failure."""

    @abstractmethod
    def get_account_summary(self) -> Dict:
        """Return {'equity': float, 'positions': list}."""


# ---------------------------------------------------------------------------
# OANDA adapter (extracts existing logic from live_test.py)
# ---------------------------------------------------------------------------

OANDA_ACCOUNT_ID = os.getenv('OANDA_ACCOUNT_ID', '')
OANDA_API_TOKEN = os.getenv('OANDA_API_TOKEN', '')
OANDA_BASE_URL = 'https://api-fxpractice.oanda.com'


class OandaAdapter(BrokerAdapter):
    """OANDA v20 REST adapter — wraps live OANDA pricing/order calls."""

    def __init__(self, instrument: str):
        super().__init__(instrument)
        self.headers = {
            'Authorization': f'Bearer {OANDA_API_TOKEN}',
            'Content-Type': 'application/json',
        }

    def execute_order(self, units, comment, stop_loss=None):
        from pipeline_utils import get_price_decimals
        from live_test import _get_instrument_sizing
        url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/orders'
        decimals = get_price_decimals(self.instrument)
        unit_precision = _get_instrument_sizing(self.instrument)['unit_precision']
        units_str = f'{units:.{unit_precision}f}'

        order = {
            'instrument': self.instrument,
            'units': units_str,
            'type': 'MARKET',
            'timeInForce': 'FOK',
            'positionFill': 'DEFAULT',
            'tradeClientExtensions': {'comment': comment},
        }
        if stop_loss is not None:
            order['stopLossOnFill'] = {'price': f'{stop_loss:.{decimals}f}'}

        r = requests.post(url, headers=self.headers, json={'order': order}, timeout=5)
        try:
            r.raise_for_status()
        except Exception:
            print(f"  Order error detail: {r.text[:400]}")
            raise

        data = r.json()
        fill_txn = data.get('orderFillTransaction', {})
        trade_id = fill_txn.get('tradeOpened', {}).get('tradeID')

        if trade_id is None and data.get('orderCancelTransaction'):
            reason = data['orderCancelTransaction'].get('reason', 'UNKNOWN')
            raise RuntimeError(f'Order cancelled by OANDA (reason={reason})')

        if stop_loss is not None and data.get('stopLossOrderRejectTransaction'):
            reason = data['stopLossOrderRejectTransaction'].get('reason', 'UNKNOWN')
            print(f"  [WARN] Stop-loss REJECTED (reason={reason})", flush=True)

        return trade_id

    def get_current_price(self):
        try:
            url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}/pricing'
            r = requests.get(url, headers=self.headers,
                             params={'instruments': self.instrument}, timeout=5)
            r.raise_for_status()
            prices = r.json().get('prices', [])
            if prices:
                bid = float(prices[0]['bids'][0]['price'])
                ask = float(prices[0]['asks'][0]['price'])
                return (bid + ask) / 2.0
        except Exception as e:
            print(f"  Price fetch error: {e}")
        return None

    def get_account_summary(self):
        try:
            url = f'{OANDA_BASE_URL}/v3/accounts/{OANDA_ACCOUNT_ID}'
            r = requests.get(url, headers=self.headers, timeout=5)
            r.raise_for_status()
            account = r.json()['account']
            equity = float(account.get('NAV', account.get('balance', 0.0)))
            return {'equity': equity, 'positions': account.get('positions') or []}
        except Exception as e:
            print(f"  Warning: Could not fetch account: {e}")
            return {'equity': 0.0, 'positions': []}
