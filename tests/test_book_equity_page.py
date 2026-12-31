"""Tests for prop book equity reconstruction, sleeve attribution, and add/remove accounting.

Pins:
1. Entry commission is part of realized equity cash flow.
2. Closing deals attribute via positionId AND never let a broker-generated close/SL
   clientOrderId overwrite an entry order's `fix_<sleeve>` stamp.
3. Unattributed deals stay in Actual Account equity so per-sleeve rows reconcile.
4. Active vs Removed sleeves are separated cleanly (`Actual = Current + Removed + Unattr`).
5. Backtest is NEVER stitched with an artificial dollar offset onto live balance;
   instead it provides a rebased live-window reference + stale-book diff detection.
6. Book add/remove changelog parsing and period P&L impact calculation.
"""
import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "bep", ROOT / "book_equity_page.py")
bep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bep)

import sleeve_prop_pnl as spp  # noqa: E402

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


def _extract_payload(page):
    marker = '<script id="payload" type="application/json">'
    start = page.index(marker) + len(marker)
    end = page.index('</script>', start)
    return json.loads(page[start:end])


def test_entry_commission_is_part_of_the_curve():
    assert bep.deal_cash(_close()) == 97.4
    assert bep.deal_cash(_open()) == -2.0
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    assert m['total'] == 95.4
    assert m['start_balance'] == 100000.0
    assert m['book_equity'][-1][1] == 100095.4


def test_close_is_attributed_through_position_id():
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    assert [x['key'] for x in m['series']] == ['A']
    assert m['series'][0]['pnl'] == 95.4
    assert m['series'][0]['trades'] == 1


def test_broker_close_order_id_never_overwrites_fix_attribution():
    class _OrderClient:
        def get_orders(self, start, end):
            return [
                {'order_id': 1, 'position_id': 10, 'client_order_id': 'fix_A'},
                # Broker-generated numeric ID on SL/close order for same position
                {'order_id': 2, 'position_id': 10, 'client_order_id': '987654321'},
            ]

        def get_deals(self, start, end):
            return [_open(), _close()], False

    deals, owner, pos_owner = spp.fetch(
        _OrderClient(), T0 - DAY, with_positions=True, strict=True
    )
    assert pos_owner[10] == 'fix_A'
    # Even if a stale cache had a non-fix_ pos_owner, _key still checks order_owner
    key, attributed = bep._key(_open(), {'1': 'fix_A'}, {'10': '987654321'}, {'1': 'EURUSD'})
    assert key == 'A' and attributed is True


def test_unattributed_deal_stays_in_the_book_but_not_in_sleeves():
    m = bep.build_page([_open(order_id=3, pos_id=30, commission=-1.0),
                        _close(order_id=4, pos_id=30, gross=10.0)],
                       {}, {}, {'1': 'EURUSD'}, 100006.4)
    assert m['total'] == 6.4
    assert m['unattributed_pnl'] == 6.4
    keys = [x['key'] for x in m['series']]
    assert keys == ['unattributed/EURUSD']
    assert m['series'][0]['attributed'] is False
    assert m['series'][0]['status'] == 'unattributed'
    page = bep.render_html(m)
    assert 'unattributed/EURUSD' in page


def test_sleeves_add_up_to_the_book():
    deals = [_open(1, 1, 10), _close(2, 2, 10, gross=100.0),
             _open(3, 3, 30, commission=-1.0), _close(4, 4, 30, gross=10.0)]
    m = bep.build_page(deals, {'1': 'fix_A'}, {'10': 'fix_A', '30': 'fix_B'},
                       {'1': 'EURUSD'}, 100107.9)
    assert abs(sum(x['contrib'] for x in m['series']) - m['return']) < 1e-12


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
    assert keys['IDLE']['status'] == 'active'
    assert all(v == 0.0 for _, v in keys['IDLE']['curve'])


def test_removed_sleeve_separates_actual_account_from_current_book(tmp_path):
    db = tmp_path / 'book.db'
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategies (id TEXT, instrument TEXT, status TEXT)")
    conn.executemany("INSERT INTO strategies VALUES (?,?,?)", [
        ('A', 'EUR_USD', 'paper_trading'),
        ('OLD', 'XAU_USD', 'retired'),
    ])
    conn.commit(); conn.close()
    # Active sleeve A makes +95.4; removed sleeve OLD loses -204.6 -> Actual = -109.2
    deals = [
        _open(1, 1, 10, ts=T0, commission=-2.0),
        _close(2, 2, 10, ts=T0 + DAY, gross=100.0),       # A: +95.4
        _open(3, 3, 30, ts=T0, commission=-2.0),
        _close(4, 4, 30, ts=T0 + DAY, gross=-200.0),      # OLD: -204.6
    ]
    m = bep.build_page(deals, {'1': 'fix_A', '3': 'fix_OLD'},
                       {'10': 'fix_A', '30': 'fix_OLD'}, {'1': 'EURUSD'},
                       99890.8, db=str(db))
    assert abs(m['start_balance'] - 100000.0) < 1e-6
    assert abs(m['total'] - (-109.2)) < 1e-6
    assert abs(m['current_book_pnl'] - 95.4) < 1e-6
    assert abs(m['removed_pnl'] - (-204.6)) < 1e-6
    assert abs((m['current_book_pnl'] + m['removed_pnl'] + m['unattributed_pnl']) - m['total']) < 1e-9
    # Actual curve ends at broker balance; Current Book curve isolates active sleeves
    assert abs(m['book_equity'][-1][1] - 99890.8) < 1e-6
    assert abs(m['current_book_equity'][-1][1] - 100095.4) < 1e-6
    page = bep.render_html(m)
    assert 'Current book (1)' in page
    assert 'Removed (1)' in page
    assert 'OLD' in page


def test_html_has_simple_sections_and_attribution_note():
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4)
    page = bep.render_html(m)
    for needle in ('Account balance', 'Actual net P&amp;L', 'Sleeves', 'Daily P&amp;L', 'fix_&lt;sleeve&gt;'):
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


def test_backtest_stays_unstitched_and_rebases_live_reference(tmp_path):
    db = tmp_path / 'book.db'
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE strategies (id TEXT, instrument TEXT, status TEXT)")
    conn.executemany("INSERT INTO strategies VALUES (?,?,?)", [
        ('A', 'EUR_USD', 'paper_trading'),
        ('NEW', 'BTC_USD', 'paper_trading'),
    ])
    conn.commit(); conn.close()

    live0 = datetime.fromtimestamp(T0 / 1000, timezone.utc).date()
    live1 = live0 + timedelta(days=1)
    prev = live0 - timedelta(days=1)
    bt = {
        'generated_at': '2026-01-01T00:00:00+00:00',
        'start': (prev - timedelta(days=2)).isoformat(),
        'end': live1.isoformat(),
        'initial_equity': 100000.0,
        'meta': {'sleeves': ['A', 'OLD']},
        'book': [
            [(prev - timedelta(days=2)).isoformat(), 100000.0, 0.0],
            [prev.isoformat(), 300000.0, 1000.0],
            [live0.isoformat(), 303000.0, 3000.0],   # +1% vs anchor 300k
            [live1.isoformat(), 306000.0, 3000.0],   # +2% vs anchor 300k
        ],
        'sleeves': {
            'A': [[prev.isoformat(), 500.0], [live0.isoformat(), 300.0]],
            'OLD': [[prev.isoformat(), 25.0]],
        },
    }
    m = bep.build_page([_open(), _close()], {'1': 'fix_A'}, {'10': 'fix_A'},
                       {'1': 'EURUSD'}, 100095.4, db=str(db), backtest=bt)
    # Live curve stays on REAL account dollars (~100k), NEVER shifted to 300k
    assert m['book_equity'][0] == (live0, 99998.0)
    assert m['book_equity'][-1] == (live1, 100095.4)
    # Rebased live reference starts at start_balance (100k) and tracks % return (+1%, +2%)
    assert m['backtest']['live_ref'] == [
        [live0.isoformat(), 101000.0],
        [live1.isoformat(), 102000.0],
    ]
    # Detects stale backtest diff after sleeve add/remove
    assert m['backtest']['stale_added'] == ['NEW']
    assert m['backtest']['stale_removed'] == ['OLD']

    page = bep.render_html(m)
    assert 'Backtest snapshot' in page and '+1 added' in page and '-1 removed' in page
    payload = _extract_payload(page)
    assert payload['book']['actual'] == [99998.0, 100095.4]
    assert payload['backtest']['live_ref'][-1] == [live1.isoformat(), 102000.0]


def test_book_changes_parse_deploy_log_and_compute_period_pnl(tmp_path):
    live0 = datetime.fromtimestamp(T0 / 1000, timezone.utc).date()
    live1 = live0 + timedelta(days=1)
    live2 = live0 + timedelta(days=2)
    log_text = "\n".join([
        f"{live0.isoformat()}T06:00:00Z verify deploy path (same book) | book=38",
        f"{live1.isoformat()}T08:00:00Z deploy 34: remove 6, add de30eur_auto_20261128_165228_i21 | book=34",
        f"{live2.isoformat()}T01:00:00Z Add gbpusd_auto_20261220_194703_i25 | book=35",
    ])
    parsed = bep.parse_deploy_log(log_text)
    assert len(parsed) == 2
    assert parsed[0]['book_before'] == 38 and parsed[0]['book_after'] == 34
    assert parsed[0]['removed_count'] == 6 and parsed[0]['added_count'] == 2
    assert parsed[1]['added'] == ['gbpusd_auto_20261220_194703_i25']
    assert parsed[1]['added_count'] == 1 and parsed[1]['removed_count'] == 0

    deals = [
        _open(1, 1, 10, ts=T0, commission=-2.0),
        _close(2, 2, 10, ts=T0 + DAY, gross=100.0),          # live1: +97.4
        _open(3, 3, 20, ts=T0 + 2 * DAY, commission=-1.0),
        _close(4, 4, 20, ts=T0 + 2 * DAY, gross=50.0),       # live2: +46.4
    ]
    m = bep.build_page(
        deals, {'1': 'fix_A', '3': 'fix_gbpusd_auto_20261220_194703_i25'},
        {'10': 'fix_A', '20': 'fix_gbpusd_auto_20261220_194703_i25'},
        {'1': 'EURUSD'}, 100141.8, changes=parsed,
        guard_state={'last_nav': 101141.8, 'start_nav': 100000.0},
    )
    assert len(m['changes']) == 2
    assert abs(m['changes'][0]['period_pnl'] - 97.4) < 1e-6
    assert abs(m['changes'][0]['since_pnl'] - (97.4 + 46.4)) < 1e-6
    assert abs(m['changes'][1]['period_pnl'] - 46.4) < 1e-6
    assert abs(m['changes'][1]['added_pnl'] - 46.4) < 1e-6
    assert m['guard_state']['open_pnl'] == 1000.0
    page = bep.render_html(m)
    assert 'Book changes (adds &amp; removes)' in page
    assert 'NAV $101,141.80 (+$1,000.00 open)' in page
