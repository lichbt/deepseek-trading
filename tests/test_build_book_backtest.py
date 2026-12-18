"""Backtest snapshot shape consumed by book_equity_page."""
import pandas as pd

from scripts import build_book_backtest as B


def test_snapshot_keeps_book_curve_and_per_sleeve_dollars():
    result = pd.DataFrame([
        {'date': pd.Timestamp('2020-08-03'), 'equity': 100100.0, 'pnl': 100.0,
         'day_base': 100000.0, 'r__A': 0.001, 'r__B': 0.0},
        {'date': pd.Timestamp('2020-08-04'), 'equity': 100050.0, 'pnl': -50.0,
         'day_base': 100100.0, 'r__B': -0.0005, 'r__A': 0.0},
    ]).set_index('date')
    snap = B.snapshot_from_result(result, '2020-08-01', '2020-08-04',
                                  initial_equity=100000.0, meta={'venue': 'ctrader'})
    assert snap['start'] == '2020-08-01' and snap['end'] == '2020-08-04'
    assert snap['initial_equity'] == 100000.0
    assert snap['book'] == [
        ['2020-08-03', 100100.0, 100.0],
        ['2020-08-04', 100050.0, -50.0],
    ]
    assert snap['sleeves']['A'] == [['2020-08-03', 100.0]]
    assert snap['sleeves']['B'] == [['2020-08-04', -50.05]]
    assert snap['meta']['venue'] == 'ctrader'


def test_write_snapshot_is_atomic_and_valid_json(tmp_path):
    import json
    out = tmp_path / 'nested' / 'bt.json'
    B.write_snapshot({'book': [], 'sleeves': {}}, out)
    assert json.loads(out.read_text()) == {'book': [], 'sleeves': {}}
    assert not out.with_suffix('.json.tmp').exists()
