"""scripts/steer_report.py — the instrument that scores a directive's effect.

It has to stay comparable to the baseline it is scored against, so the tests
pin the two controls that make it comparable: a FIXED UTC hour window applied
identically to every night, and shares rather than counts.
"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import steer_report as sr  # noqa: E402

# Real keywords from meta_review._MECH_BUCKETS, so _mechanism_of agrees.
RAT = {
    'trend':          'momentum continuation persists after the breakout',
    'flow':           'order flow imbalance around the liquidity pocket',
    'cross-market':   'lead-lag divergence versus the related instrument',
    'event':          'post-CPI drift after the scheduled release',
    'calendar':       'turn-of-month rebalancing flow',
}


def _db(tmp_path, rows):
    """rows: list of (created_at, family)."""
    p = tmp_path / 'p.db'
    c = sqlite3.connect(str(p))
    c.execute('CREATE TABLE strategies (created_at TEXT, rationale TEXT)')
    c.executemany('INSERT INTO strategies VALUES (?,?)',
                  [(ts, RAT[f]) for ts, f in rows])
    c.commit(); c.close()
    return str(p)


def _night(date, family, n, hour='17'):
    return [('%sT%s:%02d:00' % (date, hour, k % 60), family) for k in range(n)]


def test_shares_are_percentages_of_that_night(tmp_path):
    rows = _night('2026-09-01', 'trend', 30) + _night('2026-09-01', 'flow', 10)
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    sh, n = sr.shares(per['2026-09-01'])
    assert n == 40
    assert sh['trend'] == pytest.approx(75.0)
    assert sh['flow'] == pytest.approx(25.0)
    assert sum(sh.values()) == pytest.approx(100.0)


def test_rows_outside_the_utc_window_are_ignored(tmp_path):
    rows = _night('2026-09-01', 'trend', 40) + _night('2026-09-01', 'flow', 40, hour='09')
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    _, n = sr.shares(per['2026-09-01'])
    assert n == 40                      # the 09:00 batch is a different window
    assert sr.shares(per['2026-09-01'])[0]['flow'] == 0.0


def test_window_is_half_open(tmp_path):
    rows = (_night('2026-09-01', 'trend', 5, hour='16')
            + _night('2026-09-01', 'flow', 5, hour='19'))
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    assert sr.shares(per['2026-09-01'])[1] == 5      # 16 in, 19 out


def test_night_below_min_n_is_excluded_from_baseline(tmp_path):
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03'):
        rows += _night(d, 'trend', 40)
    rows += _night('2026-09-04', 'trend', 5)          # thin night
    rows += _night('2026-09-05', 'trend', 40)         # recent
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    _, meta = sr.score(per, recent=1, min_n=30)
    assert '2026-09-04' in meta['excluded_below_min_n']
    assert '2026-09-04' not in meta['baseline_nights']


def test_elevated_family_reports_a_positive_shift(tmp_path):
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03', '2026-09-04'):
        rows += _night(d, 'trend', 38) + _night(d, 'cross-market', 2)
    # recent night: cross-market planted far above the baseline
    rows += _night('2026-09-05', 'trend', 20) + _night('2026-09-05', 'cross-market', 20)
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    got = {r['family']: r for r in sr.score(per, 1, 30)[0]}
    assert got['cross-market']['recent'] == pytest.approx(50.0)
    assert got['cross-market']['baseline_mean'] == pytest.approx(5.0)
    assert got['trend']['shift_sd'] is None or got['trend']['shift_sd'] < 0


def test_zero_sd_yields_none_not_zero_division(tmp_path):
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03'):
        rows += _night(d, 'trend', 40)               # identical every night -> sd 0
    rows += _night('2026-09-04', 'trend', 40)
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    got = {r['family']: r for r in sr.score(per, 1, 30)[0]}
    assert got['trend']['baseline_sd'] == 0.0
    assert got['trend']['shift_sd'] is None


def test_json_and_table_carry_the_same_numbers(tmp_path, capsys):
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03'):
        rows += _night(d, 'trend', 30) + _night(d, 'flow', 10)
    rows += _night('2026-09-04', 'trend', 20) + _night('2026-09-04', 'flow', 20)
    db = _db(tmp_path, rows)
    sr.main(['--db', db, '--recent', '1', '--json'])
    payload = json.loads(capsys.readouterr().out)
    flow = [f for f in payload['families'] if f['family'] == 'flow'][0]
    assert flow['recent'] == pytest.approx(50.0)
    sr.main(['--db', db, '--recent', '1', '--family', 'flow'])
    table = capsys.readouterr().out
    assert '50.0%' in table and 'flow' in table


def test_it_never_writes_to_the_db(tmp_path):
    rows = _night('2026-09-01', 'trend', 40) + _night('2026-09-02', 'trend', 40)
    db = _db(tmp_path, rows)
    before = Path(db).stat().st_mtime_ns
    sr.load_nights(db, 10, 16, 19)
    assert Path(db).stat().st_mtime_ns == before


def test_published_baseline_arithmetic_on_a_fixed_night_series(tmp_path):
    """The checkpoint arithmetic, on data that cannot move.

    This replaces a test that re-derived 6.2 / 5.5 / 0.8 from the REAL research
    DB with `--nights 9`. That baseline is unreproducible now: pipeline.db only
    retains research nights from 2026-11-26 (5 distinct dates), so the 8 baseline
    nights it was measured on no longer exist — the test was failing on data
    history, not on a regression (issue #6, 2026-12-08).

    What still has to hold is the arithmetic that makes before/after meaningful:
    recent = that night's share, baseline_mean = mean of the prior nights'
    shares, baseline_sd = their sample sd. Pinned on a synthetic series, so a
    real change in the instrument breaks it and a DB reset cannot.
    """
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03'):
        rows += _night(d, 'trend', 60) + _night(d, 'flow', 40)
    rows += _night('2026-09-04', 'trend', 80) + _night('2026-09-04', 'flow', 20)
    per = sr.load_nights(_db(tmp_path, rows), 10, 16, 19)
    got = {r['family']: r for r in sr.score(per, 1, 30)[0]}
    assert got['trend']['recent'] == pytest.approx(80.0)
    assert got['trend']['baseline_mean'] == pytest.approx(60.0)
    assert got['trend']['baseline_sd'] == pytest.approx(0.0)
    assert got['flow']['recent'] == pytest.approx(20.0)
    assert got['flow']['baseline_mean'] == pytest.approx(40.0)


def test_as_of_freezes_the_window_so_a_baseline_stays_reproducible(tmp_path):
    """--as-of clips the right edge; without it every new night slides the window.

    That slide is exactly how the published checkpoint went stale: the same
    command scored 6.2 on one week's data and 7.6 on the next with no code change.
    """
    rows = []
    for d in ('2026-09-01', '2026-09-02', '2026-09-03'):
        rows += _night(d, 'trend', 30) + _night(d, 'flow', 10)
    rows += _night('2026-09-04', 'trend', 10) + _night('2026-09-04', 'flow', 30)
    db = _db(tmp_path, rows)

    out = subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'steer_report.py'), '--db', db,
         '--nights', '10', '--recent', '1', '--json', '--as-of', '2026-09-03'],
        capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout)
    assert payload['meta']['recent_nights'] == ['2026-09-03']
    assert all(d <= '2026-09-03' for d in payload['meta']['baseline_nights'])
    fam = {f['family']: f for f in payload['families']}
    assert fam['trend']['recent'] == pytest.approx(75.0)

    # same command twice, same numbers — the property the old test wanted
    again = subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'steer_report.py'), '--db', db,
         '--nights', '10', '--recent', '1', '--json', '--as-of', '2026-09-03'],
        capture_output=True, text=True)
    assert again.stdout == out.stdout


def test_real_db_still_scores_without_error():
    """Integration smoke on the research DB: no pinned figures, no drift failure."""
    db = ROOT / 'pipeline.db'
    if not db.exists():
        pytest.skip('research pipeline.db not present')
    try:
        with sqlite3.connect(str(db)) as con:
            n_rows = con.execute('SELECT COUNT(*) FROM strategies').fetchone()[0]
    except sqlite3.Error:
        n_rows = 0
    if n_rows == 0:
        pytest.skip('research pipeline.db has no strategy history')
    out = subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'steer_report.py'),
         '--db', str(db), '--nights', '9', '--recent', '1', '--json'],
        capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    fams = json.loads(out.stdout)['families']
    assert fams, 'no families scored'
    for f in fams:
        assert 0 <= f['recent'] <= 100, f
        assert 0 <= f['baseline_mean'] <= 100, f
        assert f['baseline_sd'] >= 0, f
