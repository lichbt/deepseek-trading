"""The prop equity page is only as honest as its cash-flow reconstruction.

These tests pin the three things that silently go wrong in a deal-history page:
entry commission omitted, a CLOSE deal attributed by its close order instead of
its positionId, and an unattributed deal dropped so the per-sleeve rows no longer
add up to the book.
"""
import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "bep", ROOT / "book_equity_page.py")
bep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bep)

DAY = 86400000
T0 = 1700000000000

def _open(deal_id=1, order_id=1, pos_id=10, ts=T0, commission=-2.0):
    return {'deal_id': deal_id, 'order_id': order_id, 'position_id': pos_id,
            'symbol_id': 1, 'closed': False, 'commission': commission,
            'exec_ts': ts, 'close_ts': None, 'gross_profit': 0.0, 'swap': 0.0,
            'close_commission': 0.0, 'pnl_conversion_fee': 0.0}

def _close(deal_id=2, order_id=2, pos_id=10, ts=T0 + DAY, gross=100.0):
    return {'deal_id': deal_id, 'order_id': order_id, 'position_id': pos_id,
            'symbol_id': 1, 'closed': True, 'commission': -1.0,
            'exec_ts': ts, 'close_ts': ts, 'gross_profit': gross, 'swap': -1.0,
            'close_commission': -0.5, 'pnl_conversion_fee': -0.1}

def test_entry_commission_is_part_of_the_curve():
    # close deals alone would show +97.4; the actual cash is +95.4
    assert bep.deal_cash(_close()) == 97.4
    assert bep.deal_cash(_open()) == -2.0
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    assert m['total'] == 95.4
    assert m['start_balance'] == 100000.0
    assert m['book_equity'][-1][1] == 100095.4   # ending at broker balance

def test_close_is_attributed_through_position_id():
    # the closing orderId is not the stamped entry order; positionId is the bridge
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    assert [x['key'] for x in m['series']] == ['A']
    assert m['series'][0]['pnl'] == 95.4
    assert m['series'][0]['trades'] == 1

def test_unattributed_deal_stays_in_the_book_but_not_in_sleeves():
    m = bep.build_page([_open(order_id=3, pos_id=30, commission=-1.0),
                        _close(order_id=4, pos_id=30, gross=10.0)],
                       {}, {}, {'1': 'EURUSD'}, 100006.4)
    assert m['total'] == 6.4
    keys = [x['key'] for x in m['series']]
    assert keys == ['unattributed/EURUSD']
    assert m['series'][0]['attributed'] is False
    page = bep.render_html(m)
    assert 'Unattributed' in page and 'unattributed/EURUSD' in page

def test_sleeves_add_up_to_the_book():
    deals = [_open(1, 1, 10), _close(2, 2, 10, gross=100.0),
             _open(3, 3, 30, commission=-1.0), _close(4, 4, 30, gross=10.0)]
    m = bep.build_page(deals, {'1': 'fix_A'}, {'10': 'fix_A', '30': 'fix_B'},
                       {'1': 'EURUSD'}, 100107.9)
    assert sum(x['contrib'] for x in m['series']) == m['return']

def test_every_deployed_sleeve_appears_even_without_a_deal(tmp_path):
    db = tmp_path / 'book.db'
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategies (id TEXT, instrument TEXT, status TEXT)")
    conn.executemany("INSERT INTO strategies VALUES (?,?,?)", [
        ('A', 'EUR_USD', 'paper_trading'),
        ('IDLE', 'XAU_USD', 'paper_trading'),
        ('DEAD', 'NAS100_USD', 'retired'),
    ])
    conn.commit(); conn.close()
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4, db=str(db))
    keys = {x['key']: x for x in m['series']}
    assert set(keys) == {'A', 'IDLE'}
    assert keys['IDLE']['pnl'] == 0.0 and keys['IDLE']['trades'] == 0
    assert all(v == 0.0 for _, v in keys['IDLE']['curve'])

def test_retired_sleeve_deals_stay_out_of_the_current_count(tmp_path):
    db = tmp_path / 'book.db'
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategies (id TEXT, instrument TEXT, status TEXT)")
    conn.executemany("INSERT INTO strategies VALUES (?,?,?)", [
        ('A', 'EUR_USD', 'paper_trading'),
        ('OLD', 'XAU_USD', 'retired'),
    ])
    conn.commit(); conn.close()
    m = bep.build_page([_open(), _close(), _open(3, 3, 30), _close(4, 4, 30)],
                       {'1': 'fix_A', '3': 'fix_OLD'},
                       {'10': 'fix_A', '30': 'fix_OLD'}, {'1': 'EURUSD'},
                       100101.4, db=str(db))
    page = bep.render_html(m)
    assert 'Not in current book' in page
    assert 'OLD' in page
    assert '<span>Sleeves</span><b class="">1</b>' in page

def test_html_has_book_and_per_sleeve_sections():
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    page = bep.render_html(m)
    for needle in ('Equity', 'Sleeves', 'Per-sleeve detail', 'fix_&lt;sleeve&gt;'):
        assert needle in page

class _FakeClient:
    def get_trader(self):
        return {'account_id': 1, 'balance': 100000.0}

    def get_symbols(self):
        return {1: 'EURUSD'}

    def get_orders(self, start, end):
        return []

    def get_deals(self, start, end):
        return [], False

def test_write_from_client_handles_an_empty_book(tmp_path):
    out = tmp_path / 'nested' / 'book.html'
    m = bep.write_from_client(_FakeClient(), str(out), days=1)
    assert m['total'] == 0 and m['series'] == []
    assert 'No closed deals' in out.read_text()


def test_backtest_history_stitches_to_live_balance():
    from datetime import datetime, timedelta, timezone
    live0 = datetime.fromtimestamp(T0 / 1000, timezone.utc).date()
    prev = live0 - timedelta(days=1)
    bt = {
        'generated_at': '2026-01-01T00:00:00+00:00',
        'start': (prev - timedelta(days=2)).isoformat(),
        'end': live0.isoformat(),
        'initial_equity': 100000.0,
        'book': [
            [(prev - timedelta(days=2)).isoformat(), 100000.0, 0.0],
            [prev.isoformat(), 102000.0, 1000.0],
            [live0.isoformat(), 999999.0, 999999.0],  # live wins from live0 on
        ],
        'sleeves': {
            'A': [[prev.isoformat(), 500.0], [live0.isoformat(), 999999.0]],
            'OLD': [[prev.isoformat(), 25.0]],
        },
    }
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4, backtest=bt)
    # backtest dollars stay on the snapshot's own 100k scale; live continues from it
    bt_pts = [p for p in m['curves']['BOOK'] if p[2] == 'backtest']
    live_pts = [p for p in m['curves']['BOOK'] if p[2] == 'live']
    assert bt_pts[-1][:2] == [prev.isoformat(), 102000.0]
    assert m['backtest']['scale'] == 1.0
    assert live_pts[0][2] == 'live' and live_pts[0][0] == live0.isoformat()
    assert live_pts[0][1] == 102000.0 - 2.0  # offset onto backtest level + live day
    assert m['live_first'] == live0.isoformat()
    assert m['daily_pnl']['A'][prev.isoformat()] == 500.0
    # duplicate date from backtest payload is ignored, live deal stays
    assert m['daily_pnl']['A'][live0.isoformat()] == -2.0
    assert m['daily_pnl']['BOOK'][prev.isoformat()] == 1000.0
    page = bep.render_html(m)
    for needle in ('id="cal"', 'data-view="week"', 'data-view="day"', 'backtest',
                   'live →', 'Daily P'):
        assert needle in page or 'Daily P&amp;L' in page
    start = page.index('<script id="payload" type="application/json">')
    end = page.index('</script>', start)
    import json
    payload = json.loads(page[start + len('<script id="payload" type="application/json">'):end])
    assert payload['entities'][0]['id'] == 'BOOK'
    assert payload['entities'][0]['daily'][prev.isoformat()] == 1000.0
